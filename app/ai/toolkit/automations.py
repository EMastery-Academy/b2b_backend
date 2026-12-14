"""Built-in marketing automations (`/admin/crm/marketing/*`): the backend journeys that replaced the
ActiveCampaign builder.

Reads: every automation with its rows, switches and copy readiness; the marketing email copy; runs; one
contact as the automations see it. Writes: email copy (`mkt_*`, a draft until `ready`). Switching
automations on or off is a runtime-settings change (CRM_MARKETING_AUTOMATIONS_ENABLED and the
CRM_MARKETING_AUTOMATIONS allowlist), PUBLISH and two steps. Cancelling a run is DESTRUCTIVE and two steps.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.ai.toolkit._routes import call, fingerprint
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.ai.toolkit.runtime_settings import apply_values
from app.core.config import get_settings
from app.modules.identity.domain.scopes import INTEGRATIONS_ADMIN, MARKETING_READ, MARKETING_WRITE

READ = (MARKETING_READ, MARKETING_WRITE)
WRITE = (MARKETING_WRITE,)


def _session():  # type: ignore[no-untyped-def]
    from app.modules.marketing.infrastructure.database import marketing_session

    return marketing_session()


def _r():  # type: ignore[no-untyped-def]
    from app.modules.marketing.presentation import admin_router

    return admin_router


class NoInput(Input):
    pass


@tool("automations.list", title="Built-in automations", scopes=READ)
async def list_automations(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """Every built-in automation (hot, warm, exploring, committee, dm_invite, dm_booked, pricing_return,
    onboarding, expansion, known_visitor): whether it runs (master switch + allowlist), its rows (offset,
    email or rep task, branch, copy ready), stop tags and what follows it."""
    async with _session() as session:
        return await call(_r().marketing_automations(_=ctx.user, session=session, settings=get_settings()))


@tool("automations.templates", title="Automation email copy", scopes=READ)
async def templates(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """The marketing email copy the automations send (`mkt_*`), the keys they expect and which are ready."""
    async with _session() as session:
        return await call(_r().marketing_templates(_=ctx.user, session=session))


class TemplateIn(Input):
    template_key: str = Field(pattern=r"^mkt_[a-z0-9_]{2,70}$")
    subject: str = Field(min_length=2, max_length=200)
    heading: str | None = Field(default=None, max_length=200)
    lines: list[str] = Field(min_length=1, max_length=12)
    button_label: str | None = Field(default=None, max_length=80)
    button_url: str | None = Field(default=None, max_length=500)
    ready: bool = Field(default=False, description="false keeps it a draft (automations skip it)")


@tool("automations.template_save", title="Write automation email copy", scopes=WRITE, risk=Risk.WRITE)
async def template_save(ctx: ToolContext, data: TemplateIn) -> dict[str, Any]:
    """Write or replace one automation email's copy. Placeholders: {name} {company} {invited_by}
    {meeting_at}. With ready=false it stays a draft; ready=true means running automations start sending it."""
    from app.modules.marketing.presentation.schemas import MarketingTemplateIn

    body = MarketingTemplateIn(**data.model_dump(exclude={"template_key"}))
    async with _session() as session:
        out = await call(_r().put_marketing_template(template_key=data.template_key, body=body, admin=ctx.user,
                                                     session=session))
    ctx.record("marketing_template.saved", "crm.marketing_template", data.template_key, None,
               {"ready": data.ready, "subject": data.subject})
    return out


class RunsIn(Input):
    automation: str | None = Field(default=None, max_length=40, description="Automation key or flow run name")
    status: str | None = Field(default=None, max_length=20)
    limit: int = Field(default=50, ge=1, le=500)


@tool("automations.runs", title="Automation runs", scopes=READ)
async def runs(ctx: ToolContext, data: RunsIn) -> list[dict[str, Any]]:
    """Automation and flow runs, newest first (one per contact and automation): status, step, workflow id."""
    async with _session() as session:
        return await call(_r().marketing_runs(automation=data.automation, run_status=data.status, limit=data.limit,
                                              _=ctx.user, session=session))


class ContactIn(Input):
    email: str = Field(min_length=3, max_length=254)


@tool("automations.contact", title="A contact as the automations see it", scopes=READ)
async def contact(ctx: ToolContext, data: ContactIn) -> dict[str, Any]:
    """One marketing contact: tags, intent score, last marketing email and every automation run."""
    async with _session() as session:
        return await call(_r().marketing_contact(email=data.email, _=ctx.user, session=session))


class CancelIn(Input):
    workflow_id: str = Field(pattern=r"^crm-(mkt|flow)-[A-Za-z0-9_.:@-]{1,200}$")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("automations.cancel_run", title="Cancel an automation run", scopes=WRITE, risk=Risk.DESTRUCTIVE)
async def cancel_run(ctx: ToolContext, data: CancelIn) -> dict[str, Any]:
    """Stop one automation or flow run for one contact (it will not resume). Two steps: dry run, confirm."""
    target = f"marketing_run:{data.workflow_id}:cancel"
    if data.dry_run:
        return {"dry_run": True, "workflow_id": data.workflow_id, "effect": "the run stops before its next step",
                "confirm_token": ctx.confirm_token(target)}
    ctx.check_confirm(data.confirm_token, target)
    out = await call(_r().cancel_marketing_run(workflow_id=data.workflow_id, _=ctx.user, settings=get_settings()))
    ctx.record("marketing_run.cancelled", "crm.marketing_run", data.workflow_id, None, out)
    return out


class SwitchIn(Input):
    enabled: bool | None = Field(default=None, description="Master switch for every built-in automation")
    automations: list[str] | Literal["all"] | None = Field(
        default=None, description='The allowlist: "all" or automation keys (replaces the current list)')
    dry_run: bool = True
    confirm_token: str | None = None


@tool("automations.set_switches", title="Switch automations on or off", scopes=(INTEGRATIONS_ADMIN,),
      risk=Risk.PUBLISH)
async def set_switches(ctx: ToolContext, data: SwitchIn) -> dict[str, Any]:
    """Turn the built-in automations on or off (master switch) and choose which ones run (allowlist).
    Automations email and task real leads, so this is two steps: dry run shows the change, then confirm."""
    from app.modules.marketing.domain.automations import AUTOMATIONS

    values: dict[str, Any] = {}
    if data.enabled is not None:
        values["CRM_MARKETING_AUTOMATIONS_ENABLED"] = data.enabled
    if data.automations is not None:
        if data.automations == "all":
            values["CRM_MARKETING_AUTOMATIONS"] = "all"
        else:
            unknown = sorted(set(data.automations) - set(AUTOMATIONS))
            if unknown:
                raise ToolError("invalid_input", f"Unknown automations: {', '.join(unknown)}; "
                                                 f"pick from {', '.join(AUTOMATIONS)}")
            values["CRM_MARKETING_AUTOMATIONS"] = ",".join(sorted(set(data.automations)))
    if not values:
        raise ToolError("invalid_input", "Set enabled, automations, or both")
    return await apply_values(ctx, values, dry_run=data.dry_run, confirm_token=data.confirm_token,
                              target=f"automations:switches:{fingerprint(sorted(values.items()))}")
