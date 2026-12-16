"""WhatsApp (SendPulse bot) for the Sales Academy journeys (`/admin/crm/whatsapp/*`).

Reads: bot status (key works, balance, kill switch, test filter) and the journey templates with their
Meta approval status and variable check, and every message's text with its versions. Writes: change or
restore a message's text, write a custom template, submit missing catalog drafts to Meta for approval
(dry run by default; names already on the bot are never resubmitted) and send one test message, only to
phones listed in CRM_TEST_RECIPIENTS.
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
    Run with dry_run=true first and show the payloads; existing template names are never resubmitted."""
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
    getting the current text until the new one is approved, then it switches by itself."""
    from app.modules.sales.presentation import whatsapp_router as routes

    async with _session() as session:
        if data.dry_run:
            editor = routes.editor(session, get_settings(), client=None)

            async def check() -> dict[str, Any]:
                return {"dry_run": True, "problems": editor.check(data.key, data.text)[2]}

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


class TemplateSaveIn(Input):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{2,39}$",
                     description="New message key = the template name on the bot (not a built-in key)")
    category: str = Field(pattern=r"^(UTILITY|MARKETING)$",
                          description="UTILITY for confirmations/reminders, MARKETING for follow-ups")
    body: str = Field(default="", max_length=1024,
                      description="Arabic text with {{1}}, {{2}} … in order; must not start or end with a variable")
    params: list[str] = Field(default_factory=list, max_length=10,
                              description="What fills each {{n}}: first_name, rep_name, company, meeting_date, "
                                          "meeting_at, meeting_when, meeting_link, meeting_time, link:<content key>")
    delete: bool = Field(default=False, description="Remove this custom template (built-ins cannot be removed)")


@tool("whatsapp.template_save", title="Write a custom WhatsApp template", scopes=WRITE, risk=Risk.WRITE)
async def template_save(ctx: ToolContext, data: TemplateSaveIn) -> dict[str, Any]:
    """Add, change or remove a custom WhatsApp message (stored in CRM_WHATSAPP_CUSTOM_TEMPLATES). It is a
    draft: submit it with `whatsapp_submit_templates` (messages=[key], dry run first), wait for Meta's
    approval in `whatsapp_templates`, then use it in a flow step (`whatsapp {template: key}`). Meta does not
    allow editing a submitted template: change the text under a new key instead."""
    import json

    from app.ai.toolkit.base import ToolError
    from app.ai.toolkit.runtime_settings import _enabled, service
    from app.modules.sales.domain.whatsapp_catalog import check_custom

    _enabled()
    settings = get_settings()
    try:
        current = json.loads(settings.crm_whatsapp_custom_templates or "{}")
    except ValueError:
        current = {}
    if not isinstance(current, dict):
        current = {}
    before = current.get(data.key)
    if data.delete:
        if before is None:
            raise ToolError("not_found", f"{data.key} is not a custom template")
        current.pop(data.key)
        after = None
    else:
        after = {"category": data.category, "body": data.body, "params": list(data.params)}
        problems = check_custom(data.key, after)
        if problems:
            raise ToolError("invalid_input", "; ".join(problems))
        current[data.key] = after
    await service(ctx).update_values({"CRM_WHATSAPP_CUSTOM_TEMPLATES": json.dumps(current, ensure_ascii=False)},
                                     actor=ctx.user)
    ctx.record("whatsapp.custom_template_saved", "whatsapp_template", data.key, before, after)
    return {"key": data.key, "saved": after, "deleted": data.delete,
            "next": None if data.delete else "whatsapp_submit_templates with messages=[key] (dry run first)"}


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
