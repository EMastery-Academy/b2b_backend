"""Email tools: the email studio (keyed customer emails), and one email to one lead.

Studio tools call the studio's REST handlers (``messaging/presentation/email_studio_router.py``) with the
same scopes, so the dashboard and the AI behave identically: drafts carry an optimistic revision,
publishing makes every send use the document (two steps), test sends reach only the admin's own address
or CRM_TEST_RECIPIENTS. ``emails.send_to_lead`` reaches a real person, so it is always dry run → confirm,
and it goes through the journeys' guarded send (``sales/application/outreach.py``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable
from typing import Any, Literal, TypeVar
from uuid import UUID

from fastapi import HTTPException
from pydantic import Field, model_validator

from app.ai.toolkit._routes import tool_error
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.core.errors import IntegrationUnavailableError
from app.modules.identity.domain.scopes import (
    CONTENT_PUBLISH,
    CONTENT_READ,
    CONTENT_WRITE,
    MARKETING_READ,
    MARKETING_WRITE,
    MESSAGING_READ,
    MESSAGING_WRITE,
    SALES_WRITE,
)

T = TypeVar("T")

STUDIO_READ = (MARKETING_READ, MARKETING_WRITE, MESSAGING_READ, MESSAGING_WRITE, CONTENT_READ, CONTENT_WRITE,
               CONTENT_PUBLISH)
STUDIO_WRITE = (MARKETING_WRITE, MESSAGING_WRITE, CONTENT_WRITE, CONTENT_PUBLISH)
STUDIO_PUBLISH = (MARKETING_WRITE, MESSAGING_WRITE, CONTENT_PUBLISH)
SEND_ONE = (SALES_WRITE,)
KEY_PATTERN = r"^[a-z][a-z0-9_]{1,79}$"


async def guarded(awaitable: Awaitable[T]) -> T:
    """Run a REST handler / service call; HTTP and integration errors become tool errors."""
    try:
        return await awaitable
    except HTTPException as exc:
        raise tool_error(exc) from exc
    except IntegrationUnavailableError as exc:
        raise ToolError("unavailable", str(exc), retryable=True) from exc


def fingerprint(*parts: object) -> int:
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).digest()
    return int.from_bytes(digest[:4], "big")


def _messaging_session():  # type: ignore[no-untyped-def]
    from app.modules.messaging.infrastructure.database import messaging_session

    return messaging_session()


def _crm_session():  # type: ignore[no-untyped-def]
    from app.modules.sales.infrastructure.database import crm_session

    return crm_session()


def outreach_service(session: Any) -> Any:
    """The send/campaign service (tests swap this for one with a fake step runner and starter)."""
    from app.modules.sales.application.outreach import EmailOutreachService

    return EmailOutreachService(session, get_settings())


# ------------------------------------------------------------------ studio


class ListIn(Input):
    kind: str | None = Field(default=None, max_length=40, description="Only this kind (e.g. nurture, marketing)")


@tool("emails.list", title="List customer emails", scopes=STUDIO_READ)
async def list_emails(ctx: ToolContext, data: ListIn) -> dict[str, Any]:
    """Every keyed customer email with its studio state (code / draft / published / changed), subject,
    and where it is sent (journey rows, automations, flows)."""
    from app.modules.messaging.presentation.email_studio_router import list_emails as route

    async with _messaging_session() as session:
        library = await guarded(route(_=ctx.user, session=session))
    items = [
        {"key": i.template_key, "kind": i.kind, "subject": i.subject, "state": i.state, "source": i.source,
         "draft_revision": i.draft_revision, "published_version": i.published_version, "used_by": i.used_by}
        for i in library.items if not data.kind or i.kind == data.kind
    ]
    return {"items": items, "variables": library.variables}


class KeyIn(Input):
    key: str = Field(pattern=KEY_PATTERN)


@tool("emails.get", title="Open one email", scopes=STUDIO_READ)
async def get_email(ctx: ToolContext, data: KeyIn) -> dict[str, Any]:
    """One email's draft document (blocks), its revision, the published version and helper lists
    (tags used, video slots, link names). Edit the draft with emails.save_draft."""
    from app.modules.messaging.presentation.email_studio_router import get_email as route

    async with _messaging_session() as session:
        doc = await guarded(route(template_key=data.key, _=ctx.user, session=session, settings=get_settings()))
    return doc.model_dump(mode="json")


class DraftIn(Input):
    key: str = Field(pattern=KEY_PATTERN)
    document: dict[str, Any] = Field(description="The whole document, as emails.get returns `draft`")
    base_revision: int = Field(ge=0, description="draft_revision from emails.get (0 for a new draft)")


@tool("emails.save_draft", title="Save an email draft", scopes=STUDIO_WRITE, risk=Risk.WRITE)
async def save_draft(ctx: ToolContext, data: DraftIn) -> dict[str, Any]:
    """Save the draft (never changes what customers receive until emails.publish). A conflict means the
    draft changed meanwhile: reopen it with emails.get."""
    from app.modules.messaging.presentation.email_studio_router import DraftIn as RouteIn
    from app.modules.messaging.presentation.email_studio_router import save_draft as route

    async with _messaging_session() as session:
        out = await guarded(route(template_key=data.key, body=RouteIn(document=data.document,
                                  base_revision=data.base_revision), admin=ctx.user, session=session))
    ctx.record("email.draft_saved", "email_document", data.key, None, {"revision": out.draft_revision})
    return out.model_dump(mode="json")


class PreviewIn(Input):
    key: str = Field(pattern=KEY_PATTERN)
    document: dict[str, Any]
    sample: Literal["lead", "deal"] = "lead"
    include_html: bool = False


@tool("emails.preview", title="Preview an email", scopes=STUDIO_READ)
async def preview(ctx: ToolContext, data: PreviewIn) -> dict[str, Any]:
    """Render a document with sample values (sends nothing): subject, preheader and the text version
    (the HTML only when include_html)."""
    from app.modules.messaging.presentation.email_studio_router import PreviewIn as RouteIn
    from app.modules.messaging.presentation.email_studio_router import preview_email as route

    out = await guarded(route(template_key=data.key, body=RouteIn(document=data.document, sample=data.sample),
                              _=ctx.user, settings=get_settings()))
    result = {"subject": out.subject, "preheader": out.preheader, "text": (out.text or "")[:6000]}
    if data.include_html:
        result["html"] = out.html
    return result


class TestIn(Input):
    key: str = Field(pattern=KEY_PATTERN)
    to: str | None = Field(default=None, max_length=254,
                           description="Your own address (default) or one in CRM_TEST_RECIPIENTS")
    sample: Literal["lead", "deal"] = "lead"
    document: dict[str, Any] | None = Field(default=None, description="Default: the saved draft")


@tool("emails.test", title="Send a test email", scopes=STUDIO_WRITE, risk=Risk.WRITE)
async def test_send(ctx: ToolContext, data: TestIn) -> dict[str, Any]:
    """Send the draft (or a given document) with sample values to the admin's own address or a test
    recipient. Never reaches customers."""
    from app.modules.messaging.presentation.email_studio_router import TestIn as RouteIn
    from app.modules.messaging.presentation.email_studio_router import test_email as route

    async with _messaging_session() as session:
        out = await guarded(route(template_key=data.key, body=RouteIn(document=data.document, sample=data.sample,
                                  to=data.to), admin=ctx.user, session=session, settings=get_settings()))
    ctx.record("email.test_sent", "email_document", data.key, None, {"to": out.sent_to})
    return out.model_dump(mode="json")


class PublishIn(Input):
    key: str = Field(pattern=KEY_PATTERN)
    action: Literal["publish", "unpublish"] = "publish"
    note: str | None = Field(default=None, max_length=300)
    dry_run: bool = True
    confirm_token: str | None = None


@tool("emails.publish", title="Publish or unpublish an email", scopes=STUDIO_PUBLISH, risk=Risk.PUBLISH)
async def publish(ctx: ToolContext, data: PublishIn) -> dict[str, Any]:
    """Two steps. publish: every later send of this key uses the current draft. unpublish: back to the
    code builder / marketing copy. Call with dry_run=true, show the user what changes, then call again
    with dry_run=false and the confirm_token."""
    from app.modules.messaging.infrastructure.email_document_repository import EmailDocumentRepository
    from app.modules.messaging.presentation.email_studio_router import PublishIn as RouteIn
    from app.modules.messaging.presentation.email_studio_router import publish_email, unpublish_email

    async with _messaging_session() as session:
        row = await EmailDocumentRepository(session).get(data.key)
        if row is None or (data.action == "publish" and not row.get("draft")):
            raise ToolError("not_found", "Save a draft first (emails.save_draft)")
        if data.action == "unpublish" and not row.get("published_version"):
            raise ToolError("conflict", "This email is not published")
        revision = int(row["draft_revision"])
        target = f"{data.action}:{data.key}"
        state = {"key": data.key, "action": data.action, "draft_revision": revision,
                 "published_version": row.get("published_version"),
                 "has_changes": bool(row.get("published")) and row.get("published") != row.get("draft")}
        if data.dry_run:
            return {"dry_run": True, **state, "confirm_token": ctx.confirm_token(target, revision)}
        ctx.check_confirm(data.confirm_token, target, revision)
        if data.action == "publish":
            out = await guarded(publish_email(template_key=data.key, body=RouteIn(base_revision=revision, note=data.note),
                                              admin=ctx.user, session=session, settings=get_settings()))
            result = out.model_dump(mode="json")
        else:
            result = await guarded(unpublish_email(template_key=data.key, admin=ctx.user, session=session))
    ctx.record(f"email.{data.action}ed", "email_document", data.key, state, result)
    return {"dry_run": False, **result}


# ------------------------------------------------------------------ one lead


class SendToLeadIn(Input):
    key: str = Field(pattern=KEY_PATTERN, description="Email key (emails.list)")
    lead_id: UUID | None = None
    email: str | None = Field(default=None, max_length=254, description="Only when there is no lead record")
    ctx: dict[str, Any] = Field(default_factory=dict, description="Extra template values")
    dry_run: bool = True
    confirm_token: str | None = None

    @model_validator(mode="after")
    def _one(self) -> SendToLeadIn:
        if (self.lead_id is None) == (self.email is None):
            raise ValueError("give exactly one of lead_id or email")
        return self


@tool("emails.send_to_lead", title="Send an email to one lead", scopes=SEND_ONE, risk=Risk.WRITE, idempotent=False)
async def send_to_lead(ctx: ToolContext, data: SendToLeadIn) -> dict[str, Any]:
    """Send one keyed email to one lead (or one address). Reaches a real person, so always two steps:
    dry_run=true shows the recipient (masked) and whether the send rules block it (unsubscribed,
    bounced, test-recipient filter outside production); then call with dry_run=false and confirm_token.
    The send is recorded in the lead's timeline, commented on the Bitrix record and sent to
    ActiveCampaign as the b2b_email_sent event."""
    target = f"{data.key}:{data.lead_id or (data.email or '').strip().lower()}"
    async with _crm_session() as session:
        service = outreach_service(session)
        plan = await guarded(service.plan_lead_send(data.key, lead_id=data.lead_id, email=data.email))
        revision = fingerprint(plan["to"], ",".join(plan["blocked"]))
        if data.dry_run:
            token = ctx.confirm_token(target, revision) if plan["will_send"] else None
            return {"dry_run": True, **plan, "confirm_token": token}
        ctx.check_confirm(data.confirm_token, target, revision)
        result = await guarded(service.send_to_lead(data.key, lead_id=data.lead_id, email=data.email,
                                                    ctx=data.ctx, by=f"ai:{ctx.client}"))
    ctx.record("crm.email_sent", "lead" if data.lead_id else "email", str(data.lead_id or plan["to"]), None,
               {"key": data.key, "status": result.get("status"), "to": result.get("to")})
    return {"dry_run": False, **result}
