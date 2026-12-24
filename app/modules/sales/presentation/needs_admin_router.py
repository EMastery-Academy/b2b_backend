"""Dashboard control of company pages: page copy + form (needs pages), company brands, the
default needs-analysis template and the submitted answers.

Same scopes as the rest of the company pages (sales:read / sales:write). Edits are revisioned:
send the ``revision`` you loaded as ``base_revision``; 409 ``conflict`` carries the current one.
"""

from __future__ import annotations

import csv
import io
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.sales.application import needs_export
from app.modules.sales.application.needs_pages import NeedsError, NeedsPageService
from app.modules.sales.domain import needs_form
from app.modules.sales.domain.company_brand import FONTS, MAX_LOGO_BYTES, clean_hex, contrast, logo_etag, sniff_image
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.needs_repository import NeedsRepository
from app.modules.sales.infrastructure.repositories import CrmRepository
from app.platform.http import read_body

router = APIRouter(prefix="/admin/crm", tags=["Admin CRM"])

_read = require_permissions(SALES_READ, SALES_WRITE)
_write = require_permissions(SALES_WRITE)


def _service(session: AsyncSession, settings: Settings) -> NeedsPageService:
    return NeedsPageService(CrmRepository(session), NeedsRepository(session), None, settings)


def _http(exc: NeedsError) -> HTTPException:
    code = {"not_found": 404, "conflict": 409, "invalid": 422}.get(exc.code, 400)
    detail: dict[str, Any] = {"code": exc.code}
    if exc.issues:
        detail["errors"] = exc.issues
    if exc.current_revision is not None:
        detail["current_revision"] = exc.current_revision
    return HTTPException(status_code=code, detail=detail)


def _who(admin: AdminUser) -> str:
    return f"admin:{getattr(admin, 'email', '')}"


# --------------------------------------------------------------------------- page editor


class RepIn(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    whatsapp: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=320)
    label: str | None = Field(default=None, max_length=120)  # card heading, e.g. «تواصل مع مدير العمليات في ماستري»
    photo_url: str | None = Field(default=None, max_length=500)  # https://… or a site path like /team/x.webp


class PageConfigIn(BaseModel):
    base_revision: int = Field(ge=0)
    company: str | None = Field(default=None, max_length=200)
    slug: str | None = Field(default=None, max_length=48)
    copy_: dict[str, Any] | None = Field(default=None, alias="copy")
    form: dict[str, Any] | None = None
    rep: RepIn | None = None
    brand_id: str | None = None

    model_config = {"populate_by_name": True}


@router.get("/pages/{page_hash}/config")
async def get_page_config(
    page_hash: str,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """What the page editor edits: company, rep card, brand and (needs pages) copy + form."""
    try:
        view = await _service(session, settings).admin_view(page_hash)
    except NeedsError as exc:
        raise _http(exc) from exc
    view["fonts"] = list(FONTS)
    return view


@router.patch("/pages/{page_hash}/config")
async def update_page_config(
    page_hash: str,
    body: PageConfigIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    try:
        view = await _service(session, settings).update(
            page_hash,
            company=body.company,
            slug=body.slug,
            copy=body.copy_,
            form=body.form,
            rep=body.rep.model_dump(exclude_unset=True) if body.rep else None,
            brand_id=body.brand_id,
            base_revision=body.base_revision,
        )
    except NeedsError as exc:
        raise _http(exc) from exc
    view["fonts"] = list(FONTS)
    return view


@router.post("/pages/{page_hash}/form/reset")
async def reset_page_form(
    page_hash: str,
    body: dict | None = Body(default=None),  # {"base_revision": int}
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Replace the page's form with the current default template."""
    service = _service(session, settings)
    template = await service.template()
    try:
        return await service.update(page_hash, company=None, copy=None, form=template["doc"], rep=None, brand_id=None,
                                    base_revision=int((body or {}).get("base_revision") or 0))
    except NeedsError as exc:
        raise _http(exc) from exc


# --------------------------------------------------------------------------- answers


@router.get("/pages/{page_hash}/needs")
async def get_page_answers(
    page_hash: str,
    version_id: str | None = None,
    response_id: str | None = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """``people``: everyone who filled the form, with the versions they sent and what they have not sent
    yet. The rest is one of those in full (``version_id``, or ``response_id`` for unsent answers;
    default the latest version): the sender, progress per step, every question with its answer as
    readable text, and what changed since that person's version before."""
    try:
        return await _service(session, settings).answers_view(page_hash, version_id=version_id, response_id=response_id)
    except NeedsError as exc:
        raise _http(exc) from exc


@router.get("/pages/{page_hash}/analytics")
async def get_page_analytics(
    page_hash: str,
    days: int = 30,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """A needs page in numbers: ``opens`` (total, first, last), ``totals`` (who started, who sent,
    versions), ``days`` + ``series`` (opens and sent versions per day, KSA days), ``people`` with
    their details and versions, every sent ``versions`` row and ``notify`` (who is emailed on a send)."""
    try:
        return await _service(session, settings).analytics(page_hash, days=days)
    except NeedsError as exc:
        raise _http(exc) from exc


@router.get("/pages/{page_hash}/needs/export")
async def export_page_answers(
    page_hash: str,
    format: Literal["xlsx", "pdf", "csv"] = "xlsx",  # noqa: A002 - the query parameter's name
    version_id: str | None = None,
    response_id: str | None = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Excel (.xlsx: answers + progress sheets), PDF (company-branded report) or CSV (UTF-8 + BOM).
    One version (``version_id``) or someone's unsent answers (``response_id``); default the latest version.
    Every visible question is listed, unanswered ones too, so a draft shows what is missing."""
    service = _service(session, settings)
    try:
        report = await service.export_report(page_hash, version_id=version_id, response_id=response_id)
    except NeedsError as exc:
        raise _http(exc) from exc
    if format == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["القسم", "الرقم", "السؤال", "الإجابة"])
        for block in report["sections"]:
            for item in block["items"]:
                writer.writerow([f"{block['section']} {block['title']}", item["code"], item["label"],
                                 item["value"] if item["value"] is not None else "—"])
        body, media, name = ("\ufeff" + buffer.getvalue()).encode("utf-8"), "text/csv; charset=utf-8", needs_export.filename(report, "csv")
    else:
        body, media, name = await needs_export.render(report, format)
    return Response(content=body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                              "Cache-Control": "no-store"})


# --------------------------------------------------------------------------- brands


class BrandIn(BaseModel):
    base_revision: int = Field(ge=1)
    company: str | None = Field(default=None, max_length=200)
    website: str | None = Field(default=None, max_length=300)
    primary: str | None = None
    accent: str | None = None
    ink: str | None = None
    font: str | None = None


def _brand_out(service: NeedsPageService, brand: dict[str, Any]) -> dict[str, Any]:
    out = service.brand_admin(brand) or {}
    primary = out.get("primary")
    out["contrast"] = {
        "primary_on_white": contrast(primary, "#FFFFFF") if primary else None,
        "ink_on_white": contrast(out["ink"], "#FFFFFF") if out.get("ink") else None,
    }
    return out


@router.get("/brands")
async def list_brands(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    service = _service(session, settings)
    return {"items": [_brand_out(service, b) for b in await NeedsRepository(session).list_brands()], "fonts": list(FONTS)}


@router.get("/brands/{brand_id}")
async def get_brand(
    brand_id: str,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    repo = NeedsRepository(session)
    brand = await repo.get_brand(brand_id)
    if brand is None:
        raise HTTPException(status_code=404, detail={"code": "not_found"})
    out = _brand_out(_service(session, settings), brand)
    out["pages"] = await repo.pages_for_brand(brand_id)
    return out


@router.put("/brands/{brand_id}")
async def update_brand(
    brand_id: str,
    body: BrandIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Colours are #RRGGBB (empty clears); ``font`` one of the listed fonts. Changes every page of the company."""
    fields: dict[str, Any] = {}
    errors = []
    for name, column in (("primary", "primary_hex"), ("accent", "accent_hex"), ("ink", "ink_hex")):
        value = getattr(body, name)
        if value is None:
            continue
        cleaned = clean_hex(value)
        if value.strip() and cleaned is None:
            errors.append({"path": f"/{name}", "message": "لون غير صالح (#RRGGBB)"})
        fields[column] = cleaned
    if body.font is not None:
        if body.font not in FONTS:
            errors.append({"path": "/font", "message": "خط غير مدعوم"})
        fields["font_key"] = body.font
    if body.company is not None:
        if not body.company.strip():
            errors.append({"path": "/company", "message": "اسم الشركة مطلوب"})
        fields["company"] = body.company.strip()
    if body.website is not None:
        site = body.website.strip()
        if site and not site.startswith(("https://", "http://")):
            errors.append({"path": "/website", "message": "رابط غير صالح"})
        fields["website"] = site or None
    if errors:
        raise HTTPException(status_code=422, detail={"code": "invalid", "errors": errors})
    repo = NeedsRepository(session)
    revision = await repo.update_brand(brand_id, fields, base_revision=body.base_revision, updated_by=_who(admin))
    if revision is None:
        current = await repo.get_brand(brand_id)
        if current is None:
            raise HTTPException(status_code=404, detail={"code": "not_found"})
        raise HTTPException(status_code=409, detail={"code": "conflict", "current_revision": int(current["revision"])})
    return _brand_out(_service(session, settings), await repo.get_brand(brand_id) or {})


@router.put("/brands/{brand_id}/logo")
async def upload_brand_logo(
    brand_id: str,
    request: Request,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The raw image as the body (PNG, WebP or JPEG; <= 512 KB). SVG is refused."""
    data = await read_body(request, MAX_LOGO_BYTES)
    content_type = sniff_image(data)
    if not data or content_type is None:
        raise HTTPException(status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                            detail={"code": "unsupported", "message": "PNG أو WebP أو JPEG فقط"})
    repo = NeedsRepository(session)
    if await repo.set_brand_logo(brand_id, data=data, content_type=content_type, etag=logo_etag(data),
                                 updated_by=_who(admin)) is None:
        raise HTTPException(status_code=404, detail={"code": "not_found"})
    return _brand_out(_service(session, settings), await repo.get_brand(brand_id) or {})


@router.delete("/brands/{brand_id}/logo")
async def delete_brand_logo(
    brand_id: str,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    repo = NeedsRepository(session)
    if await repo.set_brand_logo(brand_id, data=None, content_type=None, etag=None, updated_by=_who(admin)) is None:
        raise HTTPException(status_code=404, detail={"code": "not_found"})
    return _brand_out(_service(session, settings), await repo.get_brand(brand_id) or {})


# --------------------------------------------------------------------------- default template


class TemplateIn(BaseModel):
    base_revision: int = Field(ge=0)
    doc: dict[str, Any]


@router.get("/needs/template")
async def get_needs_template(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The form new needs pages copy. ``custom`` false = the built-in template (revision 0)."""
    return await _service(session, settings).template()


@router.put("/needs/template")
async def save_needs_template(
    body: TemplateIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    issues = needs_form.validate_doc(body.doc)
    if issues:
        raise HTTPException(status_code=422, detail={"code": "invalid", "errors": [i.as_dict() for i in issues]})
    repo = NeedsRepository(session)
    revision = await repo.save_template(needs_form.TEMPLATE_KEY, title=str(body.doc.get("title") or "نموذج تحليل الاحتياج"),
                                        doc=body.doc, base_revision=body.base_revision, updated_by=_who(admin))
    if revision is None:
        current = await repo.get_template(needs_form.TEMPLATE_KEY)
        raise HTTPException(status_code=409, detail={"code": "conflict",
                                                     "current_revision": int((current or {}).get("revision") or 0)})
    return await _service(session, settings).template()


@router.delete("/needs/template")
async def reset_needs_template(
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Back to the built-in template (pages already made keep their own copy)."""
    await NeedsRepository(session).delete_template(needs_form.TEMPLATE_KEY)
    return await _service(session, settings).template()
