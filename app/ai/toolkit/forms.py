"""Landing-page forms (`/admin/crm/forms*`): configured forms, their submissions, and resending the
"new submission" email. Webhook secrets are never shown (only whether one is configured)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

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


@tool("forms.list", title="Landing forms", scopes=READ)
async def list_forms(ctx: ToolContext, data: NoInput) -> list[dict[str, Any]]:
    """Configured forms: key, title, webhook path, who is notified (and the fallback), forward URL, and
    whether the webhook secret is set."""
    return await call(_r().list_forms(_=ctx.user, settings=get_settings()))


class SubmissionsIn(Input):
    form_key: str | None = Field(default=None, max_length=60)
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


@tool("forms.submissions", title="Form submissions", scopes=READ)
async def submissions(ctx: ToolContext, data: SubmissionsIn) -> dict[str, Any]:
    """Form submissions, newest first, with their fields and notification status."""
    async with _session() as session:
        return await call(_r().list_form_submissions(form_key=data.form_key, limit=data.limit, offset=data.offset,
                                                     _=ctx.user, session=session))


class NotifyIn(Input):
    submission_id: UUID


@tool("forms.notify", title="Resend a form notification", scopes=WRITE, risk=Risk.WRITE)
async def notify(ctx: ToolContext, data: NotifyIn) -> dict[str, Any]:
    """Send the "new submission" email again to the form's recipients (e.g. after fixing them)."""
    async with _session() as session:
        out = await call(_r().resend_form_notification(submission_id=data.submission_id, _=ctx.user,
                                                       session=session, settings=get_settings()))
    ctx.record("form.notified", "crm.form_submission", data.submission_id, None, {"status": out.get("status")})
    return out
