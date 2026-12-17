"""WhatsApp (SendPulse bot) for the Sales Academy journeys (`/admin/crm/whatsapp/*`).

Reads: bot status (key works, balance, kill switch, test filter) and the journey templates with their
Meta approval status and variable check, and every message's text with its versions. Writes: change or
restore a message's text, write or delete a custom template, submit missing catalog drafts to Meta for
approval (dry run by default; names already on the bot are never resubmitted) and send one test message,
only to phones listed in CRM_TEST_RECIPIENTS.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.ai.toolkit._routes import call
from app.ai.toolkit.base import Input, Risk, ToolContext, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE

READ = (SALES_READ, SALES_WRITE)
WRITE = (SALES_WRITE,)


def _r():  # type: ignore[no-untyped-def]
    from app.modules.sales.presentation import admin_router

    return admin_router


def _session():  # type: ignore[no-untyped-def]
    from app.modules.sales.infrastructure.database import crm_session

    return crm_session()


class NoInput(Input):
    pass


@tool("whatsapp.status", title="WhatsApp bot status", scopes=READ)
async def status(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """The SendPulse bot: key works, bot found and its phone, account balance / free conversations, the
    WhatsApp kill switch and whether only test recipients receive messages."""
    return await call(_r().whatsapp_status(_=ctx.user, settings=get_settings()))


class TemplatesIn(Input):
    refresh: bool = True


@tool("whatsapp.templates", title="WhatsApp journey templates", scopes=READ)
async def templates(ctx: ToolContext, data: TemplatesIn) -> dict[str, Any]:
    """Every journey message with its template, Meta approval status and variable check. Messages with
    ready=false are skipped by the journeys until fixed."""
    return await call(_r().whatsapp_templates(refresh=data.refresh, _=ctx.user, settings=get_settings()))


class SubmitIn(Input):
    messages: list[str] = Field(default_factory=list, max_length=50, description="Empty = every missing draft")
    dry_run: bool = Field(default=True, description="true returns the payloads only")


@tool("whatsapp.submit_templates", title="Submit WhatsApp templates for approval", scopes=WRITE, risk=Risk.WRITE)
async def submit_templates(ctx: ToolContext, data: SubmitIn) -> dict[str, Any]:
    """Send catalog drafts that are not on the bot yet to SendPulse for Meta approval (minutes to 24 h).
    Run with dry_run=true first and show the payloads and `warnings`; existing template names are never
    resubmitted. A rejection emails the WhatsApp account's managers: never submit test text."""
    from app.modules.sales.presentation.schemas import WhatsAppSubmitIn

    out = await call(_r().submit_whatsapp_templates(body=WhatsAppSubmitIn(**data.model_dump()), _=ctx.user,
                                                    settings=get_settings()))
    if not data.dry_run:
        submitted = [row.get("message") for row in out.get("results", []) if row.get("action") == "submitted"]
        ctx.record("whatsapp.templates_submitted", "whatsapp_template", ",".join(map(str, submitted))[:200] or "-",
                   None, {"submitted": submitted})
    return out


class TestIn(Input):
    phone: str = Field(min_length=8, max_length=32, description="Must be listed in CRM_TEST_RECIPIENTS")
    message: str = Field(default="lead_welcome", max_length=60)
    values: dict[str, str] = Field(default_factory=dict)


@tool("whatsapp.test", title="Send a WhatsApp test", scopes=WRITE, risk=Risk.WRITE)
async def test(ctx: ToolContext, data: TestIn) -> dict[str, Any]:
    """Send one catalog message with sample values to a test phone (CRM_TEST_RECIPIENTS only, in every
    environment)."""
    from app.modules.sales.presentation.schemas import WhatsAppTestIn

    async with _session() as session:
        out = await call(_r().send_whatsapp_test(body=WhatsAppTestIn(**data.model_dump()), admin=ctx.user,
                                                 session=session, settings=get_settings()))
    ctx.record("whatsapp.test_sent", "whatsapp_template", data.message, None, {"template": out.get("template")})
    return {key: out.get(key) for key in ("sent", "template", "message_id")}


class MessagesIn(Input):
    key: str | None = Field(default=None, max_length=60, description="Only this message")
    refresh: bool = False


@tool("whatsapp.messages", title="WhatsApp message texts", scopes=READ)
async def messages(ctx: ToolContext, data: MessagesIn) -> dict[str, Any]:
    """The text of every WhatsApp message with its saved versions, Meta's status of each, the variables it
    may use, and `sending_version`: the text customers get now (0 = built in, null = skipped)."""
    from app.modules.sales.presentation import whatsapp_router as routes

    async with _session() as session:
        out = await call(routes.list_messages(refresh=data.refresh, _=ctx.user, session=session, settings=get_settings()))
    if data.key:
        out["messages"] = [item for item in out["messages"] if item["key"] == data.key]
    return out


class MessageEditIn(Input):
    key: str = Field(max_length=60, description="Message key from whatsapp_messages")
    text: str = Field(min_length=1, max_length=1100,
                      description="Full new text; variables by name, e.g. {first_name}. No variable first or last.")
    dry_run: bool = Field(default=True, description="true only checks the text")


@tool("whatsapp.message_edit", title="Edit a WhatsApp message", scopes=WRITE, risk=Risk.WRITE)
async def message_edit(ctx: ToolContext, data: MessageEditIn) -> dict[str, Any]:
    """Change the text of any WhatsApp message. It is submitted to Meta as a new template; customers keep
    getting the current text until the new one is approved, then it switches by itself. A rejection emails the
    WhatsApp account's managers: run dry_run first, show the user its `warnings`, and never submit test text."""
    from app.modules.sales.presentation import whatsapp_router as routes

    async with _session() as session:
        if data.dry_run:
            async def check() -> dict[str, Any]:
                editor = routes.editor(session, get_settings(), client=routes._client(get_settings()))
                return {"dry_run": True, **await editor.review(data.key, data.text)}

            return await call(routes.run(check))
        out = await call(routes.save_message(body=routes.TextIn(text=data.text), key=data.key, admin=ctx.user,
                                             session=session, settings=get_settings()))
    ctx.record("whatsapp.message_edited", "whatsapp_message", data.key, None, {"text": data.text})
    return out


class MessageRestoreIn(Input):
    key: str = Field(max_length=60)
    version: int = Field(ge=0, description="0 = the built-in text")


@tool("whatsapp.message_restore", title="Restore a WhatsApp text", scopes=WRITE, risk=Risk.WRITE)
async def message_restore(ctx: ToolContext, data: MessageRestoreIn) -> dict[str, Any]:
    """Use an older text of a WhatsApp message again. It needs no new approval."""
    from app.modules.sales.presentation import whatsapp_router as routes

    async with _session() as session:
        out = await call(routes.restore_message(key=data.key, version=data.version, admin=ctx.user, session=session,
                                                settings=get_settings()))
    ctx.record("whatsapp.message_restored", "whatsapp_message", data.key, None, {"version": data.version})
    return out


async def _desk(ctx: ToolContext, session: Any) -> Any:
    from app.ai.toolkit.runtime_settings import _enabled, service
    from app.modules.sales.presentation import whatsapp_router as routes

    _enabled()

    async def build() -> Any:
        return await routes.desk(session, get_settings(), service(ctx), ctx.user)

    return await call(build())


async def _run(step: Any) -> Any:
    """One desk call with the routes' error mapping."""
    from app.modules.sales.presentation import whatsapp_router as routes

    return await call(routes.run(step))


class TemplateButton(Input):
    type: str = Field(pattern=r"^(QUICK_REPLY|URL)$")
    text: str = Field(max_length=25)
    url: str | None = Field(default=None, max_length=2000, description="URL buttons: a fixed https:// address")


class TemplateSaveIn(Input):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{2,39}$",
                     description="New message key = the template name on the bot (not a built-in key)")
    category: str = Field(pattern=r"^(UTILITY|MARKETING)$",
                          description="UTILITY for confirmations/reminders, MARKETING for follow-ups")
    body: str = Field(min_length=1, max_length=1100,
                      description="Arabic text with variables by name ({first_name}) or numbered with `params` "
                                  "({{1}}, {{2}} …); must not start or end with a variable")
    params: list[str] = Field(default_factory=list, max_length=10,
                              description="Only for numbered variables, what fills each {{n}}: first_name, rep_name, "
                                          "company, meeting_date, meeting_at, meeting_when, meeting_link, "
                                          "meeting_time, link:<content key>")
    header: str | None = Field(default=None, max_length=60, description="Optional text header, no variables")
    footer: str | None = Field(default=None, max_length=60, description="Optional footer, no variables")
    buttons: list[TemplateButton] = Field(
        default_factory=list, max_length=10,
        description="Optional. A tap on a QUICK_REPLY counts as a customer reply and stops their follow-ups")


@tool("whatsapp.template_save", title="Write a custom WhatsApp template", scopes=WRITE, risk=Risk.WRITE)
async def template_save(ctx: ToolContext, data: TemplateSaveIn) -> dict[str, Any]:
    """Write a new custom WhatsApp message, or change one that was not submitted yet. It is a draft: submit
    it with `whatsapp_submit_templates` (messages=[key], dry run first), wait for Meta's approval in
    `whatsapp_messages`, then use it in a flow step (`whatsapp {template: key}`). Once submitted, change its
    text with `whatsapp_message_edit`. Delete with `whatsapp_template_delete`."""
    from app.modules.sales.application.whatsapp_editor import to_named
    from app.modules.sales.application.whatsapp_templates import spec_of

    text = to_named(data.body, data.params) if data.params else data.body
    spec = spec_of(category=data.category, text=text, header=data.header, footer=data.footer,
                   buttons=[button.model_dump() for button in data.buttons])
    async with _session() as session:
        desk = await _desk(ctx, session)
        saved = await _run(lambda: desk.save(data.key, spec))
    ctx.record("whatsapp.custom_template_saved", "whatsapp_template", data.key, None, spec)
    return {"key": data.key, "saved": spec, "draft": saved["draft"],
            "next": "whatsapp_submit_templates with messages=[key] (dry run first)"}


class TemplateDeleteIn(Input):
    key: str = Field(max_length=60, description="Message key from whatsapp_messages")
    version: int | None = Field(default=None, ge=0, description="One text (0 = the original). Empty = the whole "
                                                                "message; only for custom ones nothing uses")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("whatsapp.template_delete", title="Delete a WhatsApp template", scopes=WRITE, risk=Risk.DESTRUCTIVE)
async def template_delete(ctx: ToolContext, data: TemplateDeleteIn) -> dict[str, Any]:
    """Delete a template from WhatsApp for good; its name cannot be used again. Two steps. Refused when
    customers would stop getting a message, and for templates of other campaigns on the same number.
    `replacement` = the text customers get instead."""
    from app.ai.toolkit._routes import fingerprint

    async with _session() as session:
        desk = await _desk(ctx, session)
        target = f"whatsapp:delete:{data.key}:{'all' if data.version is None else data.version}"
        if data.version is None:
            message = await _run(lambda: desk.preview_message(data.key))
            summary = {"uses": message["uses"], "can_delete": message["can_remove"],
                       "templates": sorted({v["template"] for v in message["versions"] if v["status"] not in (None, "DELETED")})}
        else:
            found = await _run(lambda: desk.preview_version(data.key, data.version))
            summary = {name: found[name] for name in ("template", "text", "status", "can_delete", "delete_blocked_by",
                                                      "replacement")}
        revision = fingerprint(target, summary)
        if data.dry_run:
            token = ctx.confirm_token(target, revision) if summary["can_delete"] else None
            return {"dry_run": True, "key": data.key, **summary, "confirm_token": token}
        ctx.check_confirm(data.confirm_token, target, revision)
        if data.version is None:
            await _run(lambda: desk.delete_message(data.key))
        else:
            await _run(lambda: desk.delete_version(data.key, data.version))
    ctx.record("whatsapp.template_deleted", "whatsapp_template", data.key, summary, None)
    return {"key": data.key, "version": data.version, "deleted": True}


def _register() -> None:
    import json

    from app.ai.mcp.resources import EXTRA
    from app.core.mcp import Resource

    async def messages_reference() -> str:
        from app.ai.toolkit.emails import _messaging_session  # same session the email tools use
        from app.modules.sales.domain.whatsapp_catalog import CATALOG, parse_custom, resolve, parse_overrides

        settings = get_settings()
        custom = parse_custom(settings.crm_whatsapp_custom_templates)
        overrides = parse_overrides(settings.crm_whatsapp_templates)
        whatsapp = []
        for key in [*CATALOG, *custom]:
            entry = resolve(key, overrides, custom)
            if entry is None:
                continue
            whatsapp.append({"key": key, "template": entry.name, "category": entry.category,
                             "params": list(entry.body_params), "body": entry.draft, "custom": key in custom})
        emails: list[dict[str, Any]] = []
        try:
            from app.modules.messaging.infrastructure.email_document_repository import EmailDocumentRepository

            async with _messaging_session() as session:
                for row in await EmailDocumentRepository(session).list():
                    emails.append({"key": row.get("template_key"), "name": row.get("name"),
                                   "published": bool(row.get("published_version"))})
        except Exception as exc:  # noqa: BLE001 - the WhatsApp half is still useful
            emails = [{"error": f"email studio unavailable: {str(exc)[:120]}"}]
        return json.dumps({
            "whatsapp": whatsapp,
            "emails": emails,
            "approval": "Live Meta status per template: whatsapp_templates. Only APPROVED templates are sent.",
            "edit": "whatsapp_message_edit (text of any WhatsApp message; whatsapp_messages shows the text sent now), "
                    "whatsapp_template_save (new custom WhatsApp), emails_save_draft / emails_publish (emails)",
        }, ensure_ascii=False, indent=2, default=str)

    if not any(item.uri == "b2b://reference/messages" for item in EXTRA):
        EXTRA.append(Resource("b2b://reference/messages", "messages",
                              "Every WhatsApp template (built-in and custom, with its text) and every email.",
                              "application/json", messages_reference, scopes=READ, title="Message catalog"))


_register()
