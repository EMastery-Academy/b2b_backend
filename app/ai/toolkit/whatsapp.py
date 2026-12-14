"""WhatsApp (SendPulse bot) for the Sales Academy journeys (`/admin/crm/whatsapp/*`).

Reads: bot status (key works, balance, kill switch, test filter) and the journey templates with their
Meta approval status and variable check. Writes: submit missing catalog drafts to Meta for approval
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

    out = await call(_r().send_whatsapp_test(body=WhatsAppTestIn(**data.model_dump()), admin=ctx.user,
                                             settings=get_settings()))
    ctx.record("whatsapp.test_sent", "whatsapp_template", data.message, None, {"template": out.get("template")})
    return {key: out.get(key) for key in ("sent", "template", "message_id")}
