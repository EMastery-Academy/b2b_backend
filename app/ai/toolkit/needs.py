"""Needs-analysis pages («نموذج تحليل الاحتياج») end to end: page copy, rep card, the form (per page and
the default template), the company brand (colours, font, logo), answers, reopen and downloads.

Same services and checks as the dashboard (`/admin/crm/pages/{hash}/config`, `/admin/crm/brands*`,
`/admin/crm/needs/template`). Every edit takes `base_revision` and returns the new one; a 409 carries
`current_revision`. Resetting a form or the template throws edits away, so those are DESTRUCTIVE and
two-step. Tool names stay under `pages.` so a token scoped to the pages group sees them.

Resources: b2b://reference/needs-form (how a form is built), b2b://needs/template, b2b://needs/pages,
b2b://needs/pages/{hash}, b2b://needs/pages/{hash}/answers, b2b://needs/brands/{brand_id}.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Any

from pydantic import ConfigDict, Field, model_validator

from app.ai.mcp.prompts import PROMPTS
from app.ai.mcp.resources import EXTRA, EXTRA_TEMPLATES
from app.ai.toolkit._routes import call
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.core.mcp import Prompt, PromptArgument, Resource, ResourceTemplate
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.sales.domain import needs_form, needs_form_edit
from app.modules.sales.domain.company_brand import FONTS, MAX_LOGO_BYTES

READ = (SALES_READ, SALES_WRITE)
WRITE = (SALES_WRITE,)
GROUP = "pages"
HASH = Field(min_length=12, max_length=12, pattern=r"^[A-Za-z0-9]{12}$")


def _n():  # type: ignore[no-untyped-def]
    from app.modules.sales.presentation import needs_admin_router

    return needs_admin_router


def _session():  # type: ignore[no-untyped-def]
    from app.modules.sales.infrastructure.database import crm_session

    return crm_session()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _downloads(page_hash: str) -> dict[str, str]:
    """The company's own PDF / Excel links (work once something is saved on the page)."""
    base = get_settings().crm_company_pages_base_url.rstrip("/")
    return {fmt: f"{base}/api/v1/crm/pages/{page_hash}/needs/export?format={fmt}" for fmt in ("pdf", "xlsx")}


async def _config(session: Any, page_hash: str) -> dict[str, Any]:
    n = _n()
    view = await call(n.get_page_config(page_hash=page_hash, _=None, session=session, settings=get_settings()))
    if view.get("kind") != "needs":
        raise ToolError("invalid_input", "This is not a needs-analysis page (pages_list shows each page's kind)")
    return view


def _page_summary(view: dict[str, Any], *, questions: bool) -> dict[str, Any]:
    needs = view.get("needs") or {}
    return {
        "hash": view["hash"], "company": view.get("company"), "slug": view.get("slug"), "url": view.get("url"),
        "bitrix_deal_id": view.get("bitrix_deal_id"), "revision": view.get("revision"),
        "revoked_at": view.get("revoked_at"), "views": view.get("views"), "rep": view.get("rep"),
        "brand": view.get("brand"), "copy": needs.get("copy"),
        "form": {"title": (needs.get("form") or {}).get("title"),
                 "steps": needs_form_edit.outline(needs.get("form") or {}, questions=questions)},
        "fonts": list(FONTS),
    }


# --------------------------------------------------------------------------- read


class PageIn(Input):
    page_hash: str = HASH
    questions: bool = Field(default=False, description="Include each step's questions in the outline")


@tool("pages.needs_get", title="A needs-analysis page: copy, rep, brand, form outline", scopes=READ)
async def needs_get(ctx: ToolContext, data: PageIn) -> dict[str, Any]:
    """Everything the page editor edits (company, slug, rep card, brand, copy texts and the form as an
    outline), the page revision for edits, progress, where a draft stopped and the company's own
    PDF / Excel download links."""
    async with _session() as session:
        view = await _config(session, data.page_hash)
        answers = await call(_n().get_page_answers(page_hash=data.page_hash, _=None, session=session,
                                                   settings=get_settings()))
    out = _page_summary(view, questions=data.questions)
    out["response"] = {key: answers.get(key) for key in ("status", "progress_pct", "step", "respondent_name",
                                                          "respondent_email", "submitted_at", "updated_at")}
    out["downloads"] = _downloads(data.page_hash) if answers.get("status") in ("draft", "submitted") else None
    return out


class FormIn(Input):
    page_hash: str | None = Field(default=None, min_length=12, max_length=12, description="A page's own form")
    template: bool = Field(default=False, description="The default template that new needs pages copy")
    step_id: str | None = Field(default=None, max_length=40, description="Only this step (smaller result)")

    @model_validator(mode="after")
    def _one_target(self) -> FormIn:
        if bool(self.page_hash) == bool(self.template):
            raise ValueError("give page_hash or template=true (one of them)")
        return self


async def _form(session: Any, data: FormIn) -> tuple[dict[str, Any], int]:
    if data.template:
        template = await call(_n().get_needs_template(_=None, session=session, settings=get_settings()))
        return template["doc"], int(template["revision"])
    view = await _config(session, data.page_hash or "")
    return (view.get("needs") or {}).get("form") or needs_form.default_template(), int(view["revision"])


@tool("pages.needs_form_get", title="A needs form (page or template) in full", scopes=READ)
async def needs_form_get(ctx: ToolContext, data: FormIn) -> dict[str, Any]:
    """The full form document (or one step of it) with the revision to send back with edits. Read
    b2b://reference/needs-form for question types and fields."""
    async with _session() as session:
        doc, revision = await _form(session, data)
    if data.step_id:
        step = next((s for s in doc.get("steps") or [] if s.get("id") == data.step_id), None)
        if step is None:
            raise ToolError("not_found", f"No step {data.step_id!r}")
        return {"revision": revision, "step": step}
    return {"revision": revision, "doc": doc}


class NoIn(Input):
    pass


@tool("pages.brands_list", title="Company brands (colours, font, logo)", scopes=READ)
async def brands_list(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Every company brand, newest first, with its revision and contrast against white. A brand is
    shared by all pages of that company."""
    async with _session() as session:
        return await call(_n().list_brands(_=None, session=session, settings=get_settings()))


class BrandIdIn(Input):
    brand_id: str = Field(min_length=8, max_length=64)


@tool("pages.brand_get", title="A company brand and its pages", scopes=READ)
async def brand_get(ctx: ToolContext, data: BrandIdIn) -> dict[str, Any]:
    """Colours, font, website, logo URL, revision and the pages that use the brand."""
    async with _session() as session:
        return await call(_n().get_brand(brand_id=data.brand_id, _=None, session=session, settings=get_settings()))


# --------------------------------------------------------------------------- page edits


class RepPatch(Input):
    name: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    whatsapp: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=320)
    label: str | None = Field(default=None, max_length=120)  # card heading, e.g. «تواصل مع مدير العمليات في ماستري»
    photo_url: str | None = Field(default=None, max_length=500)  # https://… or a site path like /team/x.webp


class UpdateIn(Input):
    page_hash: str = HASH
    base_revision: int = Field(ge=1)
    company: str | None = Field(default=None, max_length=200)
    slug: str | None = Field(default=None, max_length=48, description="a-z, 0-9 and -; changes the link")
    copy_: dict[str, str | None] | None = Field(
        default=None, alias="copy",
        description="Only the texts to change (null = back to the default text). Keys: "
                    + ", ".join(needs_form.DEFAULT_COPY))
    rep: RepPatch | None = Field(default=None, description="Only the fields to change; empty string clears one")
    brand_id: str | None = Field(default=None, max_length=64, description="Use another company's brand")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


@tool("pages.needs_update", title="Edit a needs page's texts, rep card, company, link or brand",
      scopes=WRITE, risk=Risk.WRITE)
async def needs_update(ctx: ToolContext, data: UpdateIn) -> dict[str, Any]:
    """Change the hero title, intro, thanks texts, estimated minutes, privacy line, the rep card,
    the company name, the slug (the link changes: share the new one) or the brand. Unchanged fields
    keep their value. The form has its own tools (pages_needs_form_edit)."""
    n = _n()
    async with _session() as session:
        view = await _config(session, data.page_hash)
        copy_texts = None
        if data.copy_ is not None:
            unknown = sorted(set(data.copy_) - set(needs_form.DEFAULT_COPY))
            if unknown:
                raise ToolError("invalid_input", f"Unknown copy keys: {', '.join(unknown)}",
                                issues=[{"path": f"/copy/{k}", "message": "unknown key"} for k in unknown])
            current = dict((view.get("needs") or {}).get("copy") or {})
            for key, value in data.copy_.items():
                current[key] = needs_form.DEFAULT_COPY[key] if value is None else value
            copy_texts = current
        body = n.PageConfigIn(base_revision=data.base_revision, company=data.company, slug=data.slug,
                              copy=copy_texts, form=None,
                              rep=n.RepIn(**data.rep.model_dump(exclude_unset=True)) if data.rep else None,
                              brand_id=data.brand_id)
        out = await call(n.update_page_config(page_hash=data.page_hash, body=body, _=None, session=session,
                                              settings=get_settings()))
    changed = [k for k in ("company", "slug", "copy_", "rep", "brand_id") if getattr(data, k) is not None]
    ctx.record("needs_page.updated", "crm.company_page", data.page_hash, {"revision": data.base_revision},
               {"revision": out.get("revision"), "changed": changed})
    return _page_summary(out, questions=False)


class EditIn(Input):
    page_hash: str | None = Field(default=None, min_length=12, max_length=12)
    template: bool = Field(default=False, description="Edit the default template (new pages copy it)")
    base_revision: int = Field(ge=0, description="From pages_needs_form_get / pages_needs_get")
    ops: list[dict[str, Any]] = Field(min_length=1, max_length=needs_form_edit.MAX_OPS,
                                      description="Applied in order; see b2b://reference/needs-form → edit_ops")
    dry_run: bool = Field(default=False, description="Check the result without saving")

    @model_validator(mode="after")
    def _one_target(self) -> EditIn:
        if bool(self.page_hash) == bool(self.template):
            raise ValueError("give page_hash or template=true (one of them)")
        return self


async def _save_form(session: Any, ctx: ToolContext, *, page_hash: str | None, template: bool, doc: dict[str, Any],
                     base_revision: int) -> int:
    n = _n()
    if template:
        out = await call(n.save_needs_template(body=n.TemplateIn(base_revision=base_revision, doc=doc),
                                               admin=ctx.user, session=session, settings=get_settings()))
        return int(out["revision"])
    out = await call(n.update_page_config(page_hash=page_hash, body=n.PageConfigIn(base_revision=base_revision,
                                                                                    form=doc),
                                          _=None, session=session, settings=get_settings()))
    return int(out["revision"])


def _check(doc: dict[str, Any]) -> None:
    issues = needs_form.validate_doc(doc)
    if issues:
        raise ToolError("validation_failed", "The form would not be valid; nothing was saved",
                        issues=[i.as_dict() for i in issues])


@tool("pages.needs_form_edit", title="Edit a needs form step by step (page or template)",
      scopes=WRITE, risk=Risk.WRITE)
async def needs_form_edit_tool(ctx: ToolContext, data: EditIn) -> dict[str, Any]:
    """Add, change, hide, move or remove steps and questions of one page's form or of the default
    template, in one validated save. Hidden steps/questions disappear for the company but keep their
    answers. Never change a question id that already has answers: remove and add instead. Use
    dry_run=true to see the resulting outline and any problems first."""
    async with _session() as session:
        doc, revision = await _form(session, FormIn(page_hash=data.page_hash, template=data.template))
        if revision != data.base_revision and not data.dry_run:
            raise ToolError("conflict", "The form changed since you read it; read it again",
                            current_revision=revision)
        try:
            edited = needs_form_edit.apply_ops(doc, data.ops)
        except needs_form_edit.FormEditError as exc:
            raise ToolError("invalid_input", exc.message, issues=[exc.as_issue()]) from exc
        if data.dry_run:
            issues = [i.as_dict() for i in needs_form.validate_doc(edited)]
            return {"dry_run": True, "valid": not issues, "issues": issues, "revision": revision,
                    "steps": needs_form_edit.outline(edited)}
        _check(edited)
        new_revision = await _save_form(session, ctx, page_hash=data.page_hash, template=data.template, doc=edited,
                                        base_revision=data.base_revision)
    target = "template" if data.template else data.page_hash
    ctx.record("needs_form.edited", "crm.needs_form", target, {"revision": data.base_revision},
               {"revision": new_revision, "ops": [op.get("op") for op in data.ops]})
    return {"revision": new_revision, "steps": needs_form_edit.outline(edited, questions=False)}


class ReplaceIn(Input):
    page_hash: str | None = Field(default=None, min_length=12, max_length=12)
    template: bool = False
    base_revision: int = Field(ge=0)
    doc: dict[str, Any] = Field(description="The whole form document (schema in b2b://reference/needs-form)")

    @model_validator(mode="after")
    def _one_target(self) -> ReplaceIn:
        if bool(self.page_hash) == bool(self.template):
            raise ValueError("give page_hash or template=true (one of them)")
        return self


@tool("pages.needs_form_replace", title="Replace a whole needs form (page or template)", scopes=WRITE,
      risk=Risk.WRITE)
async def needs_form_replace(ctx: ToolContext, data: ReplaceIn) -> dict[str, Any]:
    """Save a complete form document, e.g. one built for a new sector or copied from another page.
    Prefer pages_needs_form_edit for small changes."""
    _check(data.doc)
    async with _session() as session:
        revision = await _save_form(session, ctx, page_hash=data.page_hash, template=data.template, doc=data.doc,
                                    base_revision=data.base_revision)
    target = "template" if data.template else data.page_hash
    ctx.record("needs_form.replaced", "crm.needs_form", target, {"revision": data.base_revision},
               {"revision": revision})
    return {"revision": revision, "steps": needs_form_edit.outline(data.doc, questions=False)}


class ResetIn(Input):
    page_hash: str | None = Field(default=None, min_length=12, max_length=12,
                                  description="Reset this page's form to the current default template")
    template: bool = Field(default=False, description="Reset the default template to the built-in one")
    dry_run: bool = True
    confirm_token: str | None = None

    @model_validator(mode="after")
    def _one_target(self) -> ResetIn:
        if bool(self.page_hash) == bool(self.template):
            raise ValueError("give page_hash or template=true (one of them)")
        return self


@tool("pages.needs_form_reset", title="Reset a needs form (page → template, template → built-in)",
      scopes=WRITE, risk=Risk.DESTRUCTIVE)
async def needs_form_reset(ctx: ToolContext, data: ResetIn) -> dict[str, Any]:
    """Throws the form's edits away. A page gets the current default template; the template goes back
    to the built-in PDF version (pages already made keep their own copy). Two steps: dry run, confirm."""
    n = _n()
    target = f"needs_form:{'template' if data.template else data.page_hash}:reset"
    async with _session() as session:
        doc, revision = await _form(session, FormIn(page_hash=data.page_hash, template=data.template))
        if data.dry_run:
            return {"dry_run": True, "revision": revision, "current_steps": len(doc.get("steps") or []),
                    "confirm_token": ctx.confirm_token(target, revision)}
        ctx.check_confirm(data.confirm_token, target, revision)
        if data.template:
            out = await call(n.reset_needs_template(_=None, session=session, settings=get_settings()))
            new_revision = int(out["revision"])
        else:
            out = await call(n.reset_page_form(page_hash=data.page_hash, body={"base_revision": revision}, _=None,
                                               session=session, settings=get_settings()))
            new_revision = int(out["revision"])
    ctx.record("needs_form.reset", "crm.needs_form", "template" if data.template else data.page_hash,
               {"revision": revision}, {"revision": new_revision})
    return {"revision": new_revision}


class ReopenIn(Input):
    page_hash: str = HASH


@tool("pages.needs_reopen", title="Reopen submitted needs answers", scopes=WRITE, risk=Risk.WRITE)
async def needs_reopen(ctx: ToolContext, data: ReopenIn) -> dict[str, Any]:
    """Unlock a submitted form so the company can edit and submit again (the rep is notified again on
    the next submit). Answers are kept."""
    async with _session() as session:
        out = await call(_n().reopen_page_answers(page_hash=data.page_hash, _=None, session=session))
    ctx.record("needs_answers.reopened", "crm.company_page", data.page_hash, {"status": "submitted"},
               {"status": "draft"})
    return out


# --------------------------------------------------------------------------- brand


class BrandIn(Input):
    brand_id: str = Field(min_length=8, max_length=64)
    base_revision: int = Field(ge=1)
    company: str | None = Field(default=None, max_length=200)
    website: str | None = Field(default=None, max_length=300)
    primary: str | None = Field(default=None, description="#RRGGBB; empty string clears")
    accent: str | None = Field(default=None, description="#RRGGBB; empty string clears")
    ink: str | None = Field(default=None, description="#RRGGBB dark colour for headers; empty string clears")
    font: str | None = Field(default=None, description="One of: " + ", ".join(FONTS))


@tool("pages.brand_update", title="Edit a company brand (colours, font, name, website)", scopes=WRITE,
      risk=Risk.WRITE)
async def brand_update(ctx: ToolContext, data: BrandIn) -> dict[str, Any]:
    """Changes every page of that company (offer, onboarding and needs). Check `contrast`: a primary
    below 3:1 on white is used only for accents. Licensed fonts cannot be loaded; pick from the list."""
    n = _n()
    body = n.BrandIn(**data.model_dump(exclude={"brand_id"}))
    async with _session() as session:
        out = await call(n.update_brand(brand_id=data.brand_id, body=body, admin=ctx.user, session=session,
                                        settings=get_settings()))
    ctx.record("brand.updated", "crm.company_brand", data.brand_id, {"revision": data.base_revision},
               {"revision": out.get("revision"),
                "changed": [k for k in ("company", "website", "primary", "accent", "ink", "font")
                            if getattr(data, k) is not None]})
    return out


_DATA_URL = re.compile(r"^data:[\w/+.-]+;base64,", re.IGNORECASE)


class LogoIn(Input):
    brand_id: str = Field(min_length=8, max_length=64)
    image_base64: str | None = Field(default=None, max_length=(MAX_LOGO_BYTES * 4) // 3 + 200,
                                     description="PNG, WebP or JPEG, at most 512 KB, base64 (a data: URL is fine). "
                                                 "Omit to remove the logo.")


@tool("pages.brand_logo", title="Set or remove a company logo", scopes=WRITE, risk=Risk.WRITE)
async def brand_logo(ctx: ToolContext, data: LogoIn) -> dict[str, Any]:
    """Upload the company logo shown next to Mastery's on every page of the company (and on its PDF
    exports). SVG and GIF are refused: convert to PNG first. Without image_base64 the logo is removed."""
    from app.modules.sales.domain.company_brand import logo_etag, sniff_image
    from app.modules.sales.infrastructure.needs_repository import NeedsRepository

    n = _n()
    raw: bytes | None = None
    content_type = None
    if data.image_base64:
        try:
            raw = base64.b64decode(_DATA_URL.sub("", data.image_base64.strip()), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolError("invalid_input", "image_base64 is not valid base64") from exc
        if len(raw) > MAX_LOGO_BYTES:
            raise ToolError("invalid_input", f"The logo is {len(raw)} bytes; at most {MAX_LOGO_BYTES}")
        content_type = sniff_image(raw)
        if content_type is None:
            raise ToolError("invalid_input", "Only PNG, WebP or JPEG")
    async with _session() as session:
        repo = NeedsRepository(session)
        done = await repo.set_brand_logo(data.brand_id, data=raw, content_type=content_type,
                                         etag=logo_etag(raw) if raw else None, updated_by=n._who(ctx.user))
        if done is None:
            raise ToolError("not_found", "No such brand")
        out = await call(n.get_brand(brand_id=data.brand_id, _=None, session=session, settings=get_settings()))
    ctx.record("brand.logo_set" if raw else "brand.logo_removed", "crm.company_brand", data.brand_id, None,
               {"bytes": len(raw) if raw else 0, "type": content_type})
    return out


# --------------------------------------------------------------------------- resources


def _reference() -> str:
    return _json({
        "what": "A needs-analysis page is /{slug}/{hash}/needs on the B2B landing: a multi-step form in the "
                "company's brand. Each page keeps its own copy of the form; new pages copy the default template.",
        "document": {
            "schema_version": needs_form.SCHEMA_VERSION,
            "shape": '{"schema_version":1,"title":str,"steps":[{"id","section","section_title","title","subtitle"?,'
                     '"hidden"?,"questions":[question,...]}]}',
            "sections": {"00": "بيانات المستجيب", "01": "الوضع الحالي", "02": "منصة التعلم", "03": "المحتوى",
                         "04": "مركز التقييم", "05": "معلومات ختامية"},
            "ids": "step and question ids: a-z, 0-9, _ (start with a letter, ≤ 40). Option values may start with "
                   "a digit. Answers are stored under the question id: never rename one that has answers.",
            "limits": {"steps": needs_form.MAX_STEPS, "questions_per_step": needs_form.MAX_QUESTIONS,
                       "options": needs_form.MAX_OPTIONS, "rows": needs_form.MAX_ROWS,
                       "label_chars": needs_form.MAX_LABEL, "answer_chars": needs_form.MAX_TEXT},
        },
        "question": {
            "common": {"id": "required", "type": "one of question_types", "label": "required (Arabic)",
                       "code": "e.g. 1.4, shown before the label", "hint": "small helper text",
                       "required": "enforced on submit only", "optional": "shows an «اختياري» badge",
                       "hidden": "not shown, not required, not counted",
                       "show_if": '{"q": <question id>, "in": [<option value>, ...]} — shown only for those answers',
                       "placeholder": "text inputs"},
            "question_types": {
                "text / email / phone / date / textarea": "free text; answer is a string",
                "single": "options [{value,label}], other? (adds «أخرى» + text under <id>_other), columns 1..4; "
                          "answer = option value",
                "multi": "same as single; answer = [option value, ...]",
                "count_table": "rows [{id,label,hint?}]; answer = {row_id: int}",
                "importance_matrix": "rows [{id,label,group?,star? (★ available in Mastery; default form uses none)}], max_essential; "
                                     "answer = {row_id: essential|desired|no}",
                "scale": "min_label, max_label; answer = 1..5",
                "rank": "rows [{id,label}], pick (top N); answer = {row_id: 1..pick}, no repeats",
                "info": "display only: body (text), table {head:[...], rows:[[...]]}, note",
            },
        },
        "copy_keys": needs_form.DEFAULT_COPY,
        "fonts": list(FONTS),
        "brand": "primary / accent / ink are #RRGGBB. The brand belongs to the company (by slug) and is shared by "
                 "its offer, onboarding and needs pages. Logo: PNG, WebP or JPEG ≤ 512 KB.",
        "edit_ops": {
            "step_update": {"step_id": "s01a", "set": {"title": "…", "hidden": True}},
            "step_add": {"step": {"id": "s06", "section": "05", "section_title": "…", "title": "…", "questions": []},
                         "after": "s05"},
            "step_remove": {"step_id": "s06"},
            "step_move": {"step_id": "s06", "to_index": 2},
            "question_add": {"step_id": "s01a", "question": {"id": "q1_20", "type": "text", "label": "…"},
                             "after": "q1_4"},
            "question_update": {"question_id": "q1_4", "set": {"required": True, "hint": None}},
            "question_remove": {"question_id": "q1_20"},
            "question_move": {"question_id": "q1_20", "step_id": "s01b", "to_index": 0},
            "notes": "null in set removes a field. Each call is applied in order and validated as a whole; "
                     "dry_run=true returns the outline and problems without saving.",
        },
        "answers": "pages_needs_answers (readable text per question) or b2b://needs/pages/{hash}/answers. The "
                   "company downloads PDF / Excel from the page; links are in pages_needs_get → downloads.",
    })


async def _template_resource() -> str:
    async with _session() as session:
        return _json(await call(_n().get_needs_template(_=None, session=session, settings=get_settings())))


async def _pages_resource() -> str:
    from app.modules.sales.presentation import admin_router

    async with _session() as session:
        rows = await call(admin_router.list_company_pages(limit=500, _=None, session=session, settings=get_settings()))
    return _json([{key: row.get(key) for key in ("page_hash", "company", "slug", "url", "bitrix_deal_id", "views",
                                                  "revoked_at", "created_at", "needs")}
                  for row in rows if row.get("kind") == "needs"])


_PAGE_URI = re.compile(r"b2b://needs/pages/(?P<hash>[A-Za-z0-9]{12})")
_ANSWERS_URI = re.compile(r"b2b://needs/pages/(?P<hash>[A-Za-z0-9]{12})/answers")
_BRAND_URI = re.compile(r"b2b://needs/brands/(?P<id>[0-9A-Fa-f-]{8,64})")


def _match(pattern: re.Pattern[str], uri: str) -> re.Match[str]:
    match = pattern.fullmatch(uri)
    if match is None:  # the registry matched already; kept for direct calls
        from app.core.mcp.resources import ResourceNotFound

        raise ResourceNotFound(uri)
    return match


async def _resource_call(uri: str, awaitable: Any) -> Any:
    from app.core.mcp.resources import ResourceNotFound

    try:
        return await call(awaitable)
    except ToolError as exc:
        if exc.code in ("not_found", "invalid_input"):
            raise ResourceNotFound(uri) from exc
        raise


async def _page_resource(uri: str) -> str:
    page_hash = _match(_PAGE_URI, uri)["hash"]
    async with _session() as session:
        view = await _resource_call(uri, _n().get_page_config(page_hash=page_hash, _=None, session=session,
                                                              settings=get_settings()))
    if view.get("kind") != "needs":
        from app.core.mcp.resources import ResourceNotFound

        raise ResourceNotFound(uri)
    out = _page_summary(view, questions=True)
    out["downloads"] = _downloads(page_hash)
    return _json(out)


async def _answers_resource(uri: str) -> str:
    page_hash = _match(_ANSWERS_URI, uri)["hash"]
    async with _session() as session:
        out = await _resource_call(uri, _n().get_page_answers(page_hash=page_hash, _=None, session=session,
                                                              settings=get_settings()))
    out.pop("answers", None)
    return _json(out)


async def _brand_resource(uri: str) -> str:
    brand_id = _match(_BRAND_URI, uri)["id"]
    async with _session() as session:
        return _json(await _resource_call(uri, _n().get_brand(brand_id=brand_id, _=None, session=session,
                                                              settings=get_settings())))


if not any(item.uri == "b2b://reference/needs-form" for item in EXTRA):
    EXTRA.extend([
        Resource("b2b://reference/needs-form", "needs-form-reference",
                 "How a needs-analysis form is built: question types, fields, answers, limits, copy keys, fonts "
                 "and the step-by-step edit operations.", "application/json", _reference, scopes=READ, group=GROUP,
                 title="Needs form reference"),
        Resource("b2b://needs/template", "needs-template",
                 "The default needs-analysis form that new needs pages copy (with its revision).",
                 "application/json", _template_resource, scopes=READ, group=GROUP, title="Needs form template"),
        Resource("b2b://needs/pages", "needs-pages",
                 "Every needs-analysis page: company, link, status, progress and where a draft stopped.",
                 "application/json", _pages_resource, scopes=READ, group=GROUP, title="Needs pages"),
    ])
    EXTRA_TEMPLATES.extend([
        ResourceTemplate("b2b://needs/pages/{hash}/answers", "needs-page-answers",
                         "A needs page's answers as readable text, progress per step and where a draft stopped.",
                         "application/json", _ANSWERS_URI, _answers_resource, scopes=READ, group=GROUP,
                         title="Needs page answers"),
        ResourceTemplate("b2b://needs/pages/{hash}", "needs-page",
                         "A needs page: copy, rep card, brand, the form outline with every question, downloads.",
                         "application/json", _PAGE_URI, _page_resource, scopes=READ, group=GROUP,
                         title="Needs page"),
        ResourceTemplate("b2b://needs/brands/{brand_id}", "company-brand",
                         "A company brand (colours, font, logo, contrast) and the pages that use it.",
                         "application/json", _BRAND_URI, _brand_resource, scopes=READ, group=GROUP,
                         title="Company brand"),
    ])

if not any(item.name == "set-up-needs-page" for item in PROMPTS):
    PROMPTS.append(Prompt(
        name="set-up-needs-page",
        title="Set up a company's needs-analysis page",
        description="Create a co-branded needs-analysis page for a company, brand it, tailor the form and copy.",
        arguments=(PromptArgument("company", "Company name (Arabic or English)", True),
                   PromptArgument("website", "Company website, for its colours and sector", False),
                   PromptArgument("deal", "Bitrix deal id, if there is one", False)),
        template=(
            "Set up the needs-analysis page («نموذج تحليل الاحتياج») for {company} (website: {website}; deal: {deal}).\n"
            "1. Read b2b://reference/needs-form.\n"
            "2. pages_create with kind=needs (bitrix_deal_id if a deal is given, otherwise company and a short "
            "English slug). Keep the hash.\n"
            "3. pages_needs_get: note brand.brand_id and the revisions.\n"
            "4. Brand: pages_brand_update with the company's primary / accent / ink colours from its site (check "
            "contrast) and a listed font; pages_brand_logo with a PNG/WebP/JPEG logo if you have one.\n"
            "5. Copy: pages_needs_update (hero_title / intro mentioning the company, estimated_minutes).\n"
            "6. Form: propose what to hide or add for this company's sector; after the user agrees, "
            "pages_needs_form_edit with dry_run=true, then without it.\n"
            "7. Give the page URL. Do not send it to the company yourself."
        ),
        scopes=WRITE,
        group=GROUP,
        defaults={"website": "unknown", "deal": "none"},
    ))


__all__: list[str] = []
