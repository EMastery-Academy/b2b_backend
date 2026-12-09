"""Email studio for the B2B operations dashboard: every customer email as an editable document.

Drafts are edited with an optimistic revision (409 on a stale save); publishing makes sends use the
document instead of the code builder / marketing copy (``build_sales_email(document=...)``).
Unpublishing returns the key to its code builder. Previews and test sends use sample values only.

Same paths as the B2C backend's crm email studio; keep them in step (dashboard ``npm run api:parity``).
Sales and marketing feed the library through ``application/email_catalog.py`` (no imports of them here).
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import (
    CONTENT_PUBLISH,
    CONTENT_READ,
    CONTENT_WRITE,
    MARKETING_READ,
    MARKETING_WRITE,
    MESSAGING_READ,
    MESSAGING_WRITE,
)
from app.modules.messaging.application import email_catalog as catalog
from app.modules.messaging.application.b2b_email import content_links, video_links
from app.modules.messaging.domain import email_documents as docs
from app.modules.messaging.infrastructure import email_documents as studio
from app.modules.messaging.infrastructure.database import get_messaging_session
from app.modules.messaging.infrastructure.email_document_repository import (
    EmailDocumentRepository,
    RevisionConflict,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/crm/emails", tags=["Admin CRM email studio"])

# Marketing/content teams edit copy; messaging scopes cover delivery admins.
_read = require_permissions(
    MARKETING_READ, MARKETING_WRITE, MESSAGING_READ, MESSAGING_WRITE, CONTENT_READ, CONTENT_WRITE, CONTENT_PUBLISH
)
# Editing a draft, previewing and test sends (test sends only reach CRM_TEST_RECIPIENTS + the caller).
_write = require_permissions(MARKETING_WRITE, MESSAGING_WRITE, CONTENT_WRITE, CONTENT_PUBLISH)
# Changing what real contacts receive.
_publish = require_permissions(MARKETING_WRITE, MESSAGING_WRITE, CONTENT_PUBLISH)

Key = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{1,79}$")]


# --------------------------------------------------------------------------- schemas


class EmailLibraryItem(BaseModel):
    template_key: str
    kind: str
    subject: str | None = None
    state: Literal["code", "draft", "published", "changed"]
    source: Literal["code", "copy", "studio"]
    draft_revision: int = 0
    published_version: int | None = None
    published_at: datetime | None = None
    published_by: str | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None
    used_by: list[str] = Field(default_factory=list)


class EmailLibraryOut(BaseModel):
    items: list[EmailLibraryItem]
    variables: dict[str, dict[str, str]]
    block_types: list[str]


class EmailDocumentOut(BaseModel):
    template_key: str
    kind: str
    draft: dict[str, Any]
    draft_revision: int
    published: dict[str, Any] | None = None
    published_version: int | None = None
    published_at: datetime | None = None
    published_by: str | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None
    seeded_from: Literal["studio", "code", "copy", "blank"]
    tags_used: list[str]
    video_slots: list[str]
    link_names: list[str]
    used_by: list[str]


class DraftIn(BaseModel):
    document: dict[str, Any]
    base_revision: int = Field(ge=0)


class DraftOut(BaseModel):
    template_key: str
    draft_revision: int


class PublishIn(BaseModel):
    base_revision: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=300)


class PublishOut(BaseModel):
    template_key: str
    published_version: int


class EmailVersionOut(BaseModel):
    version: int
    published_by: str | None
    published_at: datetime
    note: str | None


class PreviewIn(BaseModel):
    document: dict[str, Any]
    sample: Literal["lead", "deal"] = "lead"


class PreviewOut(BaseModel):
    subject: str
    preheader: str | None
    html: str
    text: str


class TestIn(BaseModel):
    document: dict[str, Any] | None = None
    sample: Literal["lead", "deal"] = "lead"
    to: str | None = Field(default=None, max_length=254)


class TestOut(BaseModel):
    sent_to: str
    message_id: str | None


# --------------------------------------------------------------------------- helpers


def _who(admin: AdminUser) -> str:
    return str(getattr(admin, "email", None) or getattr(admin, "admin_user_id", "") or "admin")


def _used_by() -> dict[str, list[str]]:
    """Where each key is sent: matrix rows / sequences (sales) and marketing automations."""
    return catalog.used_by()


def _kind(key: str) -> str:
    return studio.kind_of(key, catalog.nurture_keys())


def _known_keys(copy_rows: list[dict[str, Any]], doc_rows: list[dict[str, Any]]) -> list[str]:
    keys = [*studio.studio_keys(), *catalog.extra_keys()]
    keys += [row["template_key"] for row in copy_rows]
    keys += [row["template_key"] for row in doc_rows]
    return [k for k in dict.fromkeys(keys) if k not in studio.INTERNAL_KEYS and docs.valid_key(k)]


def _editable(key: str) -> bool:
    return key.startswith("mkt_") or key in studio.studio_keys()


def _validate(raw: dict[str, Any]) -> dict[str, Any]:
    try:
        return docs.validate_document(raw)
    except docs.DocumentError as exc:
        raise HTTPException(status_code=422, detail={"message": "document is not valid", "errors": exc.errors}) from exc


async def _seed(key: str, session: AsyncSession) -> tuple[dict[str, Any], str]:
    if key.startswith("mkt_"):
        rows = {row["template_key"]: row for row in await catalog.copy_rows(session)}
        row = rows.get(key)
        if row is not None:
            row = {**row, "lines": json.loads(row.get("lines_json") or "[]")}
        return studio.marketing_seed(row, key), "copy" if row else "blank"
    doc = studio.seed_document(key)
    if doc is None:
        raise HTTPException(status_code=404, detail="unknown email key")
    return doc, "code"


def _render(settings: Settings, key: str, doc: dict[str, Any], sample: str, to: str = "preview@example.com"):
    from app.modules.messaging.infrastructure.b2b_emails import build_sales_email

    return build_sales_email(settings, key, to_email=to, ctx=studio.preview_context(sample), document=doc)


# --------------------------------------------------------------------------- routes


@router.get("", response_model=EmailLibraryOut, summary="Every customer email with its studio state")
async def list_emails(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_messaging_session),
) -> EmailLibraryOut:
    copy_rows = await catalog.copy_rows(session)
    doc_rows = {row["template_key"]: row for row in await EmailDocumentRepository(session).list()}
    copy = {row["template_key"]: row for row in copy_rows}
    used = _used_by()
    items = []
    for key in _known_keys(copy_rows, list(doc_rows.values())):
        row = doc_rows.get(key)
        subject = None
        if row is None:
            if key.startswith("mkt_"):
                subject = (copy.get(key) or {}).get("subject")
            else:
                seed = studio.seed_document(key)
                subject = seed["meta"]["subject"] if seed else None
        state = "code"
        if row is not None:
            state = "changed" if row["published_version"] and row["has_changes"] else ("published" if row["published_version"] else "draft")
        source = "studio" if row is not None and row["published_version"] else ("copy" if key.startswith("mkt_") and (copy.get(key) or {}).get("ready") else "code")
        items.append(EmailLibraryItem(
            template_key=key,
            kind=_kind(key),
            subject=subject,
            state=state,
            source=source,
            draft_revision=int(row["draft_revision"]) if row else 0,
            published_version=row["published_version"] if row else None,
            published_at=row["published_at"] if row else None,
            published_by=row["published_by"] if row else None,
            updated_by=row["updated_by"] if row else None,
            updated_at=row["updated_at"] if row else None,
            used_by=used.get(key, []),
        ))
    return EmailLibraryOut(items=items, variables=docs.VARIABLES, block_types=list(docs.BLOCK_TYPES))


@router.get("/{template_key}", response_model=EmailDocumentOut, summary="One email: draft, published document, helpers")
async def get_email(
    template_key: Key,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_messaging_session),
    settings: Settings = Depends(get_settings),
) -> EmailDocumentOut:
    if not _editable(template_key):
        raise HTTPException(status_code=404, detail="unknown email key")
    row = await EmailDocumentRepository(session).get(template_key)
    if row is not None and row.get("draft"):
        draft, seeded = row["draft"], "studio"
    else:
        draft, seeded = await _seed(template_key, session)
    return EmailDocumentOut(
        template_key=template_key,
        kind=_kind(template_key),
        draft=draft,
        draft_revision=int(row["draft_revision"]) if row else 0,
        published=(row or {}).get("published"),
        published_version=(row or {}).get("published_version"),
        published_at=(row or {}).get("published_at"),
        published_by=(row or {}).get("published_by"),
        updated_by=(row or {}).get("updated_by"),
        updated_at=(row or {}).get("updated_at"),
        seeded_from=seeded,
        tags_used=docs.tags_used(draft),
        video_slots=sorted(video_links(settings)),
        link_names=sorted(content_links(settings)),
        used_by=_used_by().get(template_key, []),
    )


@router.put("/{template_key}/draft", response_model=DraftOut, summary="Save the draft (409 when it changed meanwhile)")
async def save_draft(
    template_key: Key,
    body: DraftIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_messaging_session),
) -> DraftOut:
    if not _editable(template_key):
        raise HTTPException(status_code=404, detail="unknown email key")
    doc = _validate(body.document)
    try:
        revision = await EmailDocumentRepository(session).save_draft(
            template_key, _kind(template_key), doc, base_revision=body.base_revision, by=_who(admin)
        )
    except RevisionConflict as exc:
        raise HTTPException(status_code=409, detail={"message": "the draft changed meanwhile", "current_revision": exc.current}) from exc
    return DraftOut(template_key=template_key, draft_revision=revision)


@router.post("/{template_key}/publish", response_model=PublishOut, summary="Sends use the current draft from now on")
async def publish_email(
    template_key: Key,
    body: PublishIn,
    admin: AdminUser = Depends(_publish),
    session: AsyncSession = Depends(get_messaging_session),
    settings: Settings = Depends(get_settings),
) -> PublishOut:
    repo = EmailDocumentRepository(session)
    row = await repo.get(template_key)
    if row is None or not row.get("draft"):
        raise HTTPException(status_code=404, detail="save a draft first")
    doc = _validate(row["draft"])
    try:
        _render(settings, template_key, doc, "deal")  # must render with sample values before it can go live
    except Exception as exc:  # noqa: BLE001 - reported to the editor
        raise HTTPException(status_code=422, detail={"message": f"the email does not render: {exc}", "errors": []}) from exc
    try:
        version = await repo.publish(template_key, base_revision=body.base_revision, by=_who(admin), note=body.note)
    except RevisionConflict as exc:
        raise HTTPException(status_code=409, detail={"message": "the draft changed meanwhile", "current_revision": exc.current}) from exc
    logger.info("crm_email_document_published", extra={"key": template_key, "version": version, "by": _who(admin)})
    return PublishOut(template_key=template_key, published_version=version)


@router.post("/{template_key}/unpublish", summary="Go back to the code builder / marketing copy")
async def unpublish_email(
    template_key: Key,
    admin: AdminUser = Depends(_publish),
    session: AsyncSession = Depends(get_messaging_session),
) -> dict[str, Any]:
    done = await EmailDocumentRepository(session).unpublish(template_key)
    if not done:
        raise HTTPException(status_code=404, detail="not published")
    logger.info("crm_email_document_unpublished", extra={"key": template_key, "by": _who(admin)})
    return {"template_key": template_key, "unpublished": True}


@router.get("/{template_key}/versions", response_model=list[EmailVersionOut], summary="Publish history")
async def email_versions(
    template_key: Key,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_messaging_session),
) -> list[EmailVersionOut]:
    return [EmailVersionOut(**row) for row in await EmailDocumentRepository(session).versions(template_key)]


@router.get("/{template_key}/versions/{version}", summary="One published version's document")
async def email_version(
    template_key: Key,
    version: int,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_messaging_session),
) -> dict[str, Any]:
    doc = await EmailDocumentRepository(session).version(template_key, version)
    if doc is None:
        raise HTTPException(status_code=404, detail="version not found")
    return {"template_key": template_key, "version": version, "document": doc}


@router.get("/{template_key}/code", summary="The email as the code builder sends it (for reset / compare)")
async def email_code(
    template_key: Key,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_messaging_session),
) -> dict[str, Any]:
    doc, seeded = await _seed(template_key, session)
    return {"template_key": template_key, "document": doc, "seeded_from": seeded}


@router.post("/{template_key}/preview", response_model=PreviewOut, summary="Render a document with sample values")
async def preview_email(
    template_key: Key,
    body: PreviewIn,
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> PreviewOut:
    doc = _validate(body.document)
    email = _render(settings, template_key, doc, body.sample)
    preheader = doc["meta"].get("preheader")
    return PreviewOut(subject=email.subject, preheader=preheader, html=email.html, text=email.text or "")


@router.post("/{template_key}/test", response_model=TestOut, summary="Send a test with sample values")
async def test_email(
    template_key: Key,
    body: TestIn = Body(default_factory=TestIn),
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_messaging_session),
    settings: Settings = Depends(get_settings),
) -> TestOut:
    """Only to the signed-in admin's own address or an address in CRM_TEST_RECIPIENTS."""
    from app.modules.messaging.application.services import NotificationService
    from app.modules.messaging.infrastructure.resend_adapter import ResendEmailSender

    own = str(getattr(admin, "email", "") or "").strip().lower()
    to = (body.to or own).strip().lower()
    allowed = {item.strip().lower() for item in (settings.crm_test_recipients or "").split(",") if "@" in item}
    if not to or (to != own and to not in allowed):
        raise HTTPException(status_code=403, detail="test emails go to your own address or CRM_TEST_RECIPIENTS only")
    if body.document is not None:
        doc = _validate(body.document)
    else:
        row = await EmailDocumentRepository(session).get(template_key)
        doc = _validate(row["draft"]) if row and row.get("draft") else (await _seed(template_key, session))[0]
    email = _render(settings, template_key, doc, body.sample, to=to)
    email = replace(email, subject=f"[اختبار] {email.subject}")
    if not settings.notifications_enabled:
        raise HTTPException(status_code=503, detail="notifications are disabled (NOTIFICATIONS_ENABLED)")
    message_id = await NotificationService(ResendEmailSender(settings)).send(email)
    logger.info("crm_email_document_test", extra={"key": template_key, "by": _who(admin)})
    return TestOut(sent_to=to, message_id=str(message_id) if message_id else None)
