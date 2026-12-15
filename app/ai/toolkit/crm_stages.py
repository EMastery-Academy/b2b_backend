"""CRM stages and pipelines: add, rename, recolour, reorder and delete Bitrix lead statuses and deal
stages, and add or rename deal pipelines.

The lead status list is shared with the other teams' campaigns on the same Bitrix portal, so these need
`integrations:admin`, every change is audited, and deleting is DESTRUCTIVE (dry run → confirm_token):
only an empty, non-system stage that no automation is set up to use can go. The inbound webhook must
act as a portal administrator (see `crm_permissions`). After each change the backend's stage map is
re-synced at once, so the board, the flows and the ladder see it immediately.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.ai.toolkit._sales import crm_db, run, sales_academy_crm
from app.ai.toolkit.base import Input, Risk, ToolContext, tool
from app.modules.identity.domain.scopes import INTEGRATIONS_ADMIN

ADMIN = (INTEGRATIONS_ADMIN,)
Kind = Literal["lead", "deal"]
COLOR = r"^#[0-9A-Fa-f]{6}$"


class StageCreateIn(Input):
    kind: Kind
    name: str = Field(min_length=1, max_length=100)
    pipeline: str | None = Field(default=None, max_length=10, pattern=r"^[0-9]+$",
                                 description="Deal pipeline id; default: the Sales Academy pipeline")
    sort: int | None = Field(default=None, ge=1, le=100000,
                             description="Position (compare SORT in crm_stages); default: after the last open stage")
    color: str | None = Field(default=None, pattern=COLOR)
    group: Literal["open", "lost"] = Field(default="open", description="lost = a failure stage (like Junk)")


@tool("crm.stage_create", title="Add a CRM stage", scopes=ADMIN, risk=Risk.WRITE)
async def stage_create(ctx: ToolContext, data: StageCreateIn) -> dict[str, Any]:
    """Add a lead status or a deal stage in Bitrix with a fresh id (UC_…). Other teams see new lead statuses
    too: say so to the user. To send messages when a lead enters it, attach a flow with
    `stage_automations_attach`."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).create_stage(
            data.kind, name=data.name, pipeline=data.pipeline, sort=data.sort, color=data.color, group=data.group))
    created = result["created"]
    ctx.record("crm.stage_created", f"crm_{data.kind}_stage", created["id"], None,
               {"name": data.name, "pipeline": created.get("pipeline")})
    return result


class StageUpdateIn(Input):
    kind: Kind
    stage_id: str = Field(min_length=1, max_length=50)
    pipeline: str | None = Field(default=None, max_length=10, pattern=r"^[0-9]+$")
    name: str | None = Field(default=None, min_length=1, max_length=100)
    sort: int | None = Field(default=None, ge=1, le=100000, description="New position (reorder)")
    color: str | None = Field(default=None, pattern=COLOR)


@tool("crm.stage_update", title="Rename, recolour or reorder a CRM stage", scopes=ADMIN, risk=Risk.WRITE)
async def stage_update(ctx: ToolContext, data: StageUpdateIn) -> dict[str, Any]:
    """Rename, recolour or move (sort) a lead status or deal stage. The id stays the same, so automations,
    the ladder and flows attached to it keep working."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).update_stage(
            data.kind, data.stage_id, pipeline=data.pipeline, name=data.name, sort=data.sort, color=data.color))
    ctx.record("crm.stage_updated", f"crm_{data.kind}_stage", data.stage_id, None,
               data.model_dump(include={"name", "sort", "color"}, exclude_none=True))
    return result


class StageDeleteIn(Input):
    kind: Kind
    stage_id: str = Field(min_length=1, max_length=50)
    pipeline: str | None = Field(default=None, max_length=10, pattern=r"^[0-9]+$")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("crm.stage_delete", title="Delete an empty CRM stage", scopes=ADMIN, risk=Risk.DESTRUCTIVE)
async def stage_delete(ctx: ToolContext, data: StageDeleteIn) -> dict[str, Any]:
    """Delete a lead status or deal stage that holds no records. Refused for the CRM's system stages and the
    No Answer ladder's statuses. Two steps: dry run (checks it is empty), then confirm."""
    target = f"crm_stage:{data.kind}:{data.pipeline or '-'}:{data.stage_id}:delete"
    if data.dry_run:
        async with crm_db() as session:
            service = sales_academy_crm(session)
            stages = await run(service.stages(data.kind, data.pipeline))
        match = next((stage for stage in stages if stage["id"] == data.stage_id), None)
        if match is None:
            return {"dry_run": True, "found": False, "detail": f"{data.stage_id} is not a {data.kind} stage here"}
        return {"dry_run": True, "found": True, "stage": match,
                "effect": "the stage is removed from Bitrix (refused if it still holds records)",
                "confirm_token": ctx.confirm_token(target)}
    ctx.check_confirm(data.confirm_token, target)
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).delete_stage(data.kind, data.stage_id, pipeline=data.pipeline))
    ctx.record("crm.stage_deleted", f"crm_{data.kind}_stage", data.stage_id, {"pipeline": data.pipeline}, None)
    return result


class PipelineCreateIn(Input):
    name: str = Field(min_length=1, max_length=100)
    sort: int | None = Field(default=None, ge=1, le=100000)


@tool("crm.pipeline_create", title="Add a deal pipeline", scopes=ADMIN, risk=Risk.WRITE)
async def pipeline_create(ctx: ToolContext, data: PipelineCreateIn) -> dict[str, Any]:
    """Add a deal pipeline in Bitrix. Bitrix gives it its default stages; add or rename stages with
    `crm_stage_create` / `crm_stage_update` (kind=deal, pipeline=<new id>)."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).create_pipeline(data.name, sort=data.sort))
    ctx.record("crm.pipeline_created", "crm_pipeline", result["created"]["id"], None, {"name": data.name})
    return result


class PipelineRenameIn(Input):
    pipeline: str = Field(min_length=1, max_length=10, pattern=r"^[0-9]+$")
    name: str = Field(min_length=1, max_length=100)


@tool("crm.pipeline_rename", title="Rename a deal pipeline", scopes=ADMIN, risk=Risk.WRITE)
async def pipeline_rename(ctx: ToolContext, data: PipelineRenameIn) -> dict[str, Any]:
    """Rename a deal pipeline (its id and stages stay)."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).rename_pipeline(data.pipeline, data.name))
    ctx.record("crm.pipeline_renamed", "crm_pipeline", data.pipeline, None, {"name": data.name})
    return result


def _register() -> None:
    import json

    from app.ai.mcp.resources import EXTRA
    from app.ai.toolkit._sales import CRM_RECORDS_READ
    from app.core.mcp import Resource

    async def permissions_reference() -> str:
        from app.modules.sales.application.admin_crm import OUTBOUND_EVENTS, REQUIRED_SCOPES

        guide: dict[str, Any] = {
            "inbound_webhook": {
                "where": "Bitrix → Developer resources → Other → Inbound webhook (edit its access permissions)",
                "scopes": {k: sorted(v) for k, v in REQUIRED_SCOPES.items()},
                "admin_user": "The webhook's user must be a portal administrator to add, edit or delete "
                              "stages and pipelines (crm.status.*, crm.category.*)",
                "env": "BITRIX24_WEBHOOK_URL and BITRIX24_FALLBACK_WEBHOOK_URL (update both if Bitrix issues a new URL)",
            },
            "outbound_webhook": {
                "where": "Bitrix → Developer resources → Other → Outbound webhook (handler https://api.b2b.emasteryacademy.com/api/v1/crm/webhooks/bitrix24)",
                "events": OUTBOUND_EVENTS,
                "token": "BITRIX24_OUTBOUND_TOKEN = the webhook's application token",
            },
        }
        try:
            async with crm_db() as session:
                guide["live"] = await run(sales_academy_crm(session).permissions())
        except Exception as exc:  # noqa: BLE001 - the static checklist is still useful
            guide["live"] = {"error": str(exc)[:200]}
        return json.dumps(guide, ensure_ascii=False, indent=2, default=str)

    if not any(item.uri == "b2b://reference/bitrix-permissions" for item in EXTRA):
        EXTRA.append(Resource("b2b://reference/bitrix-permissions", "bitrix-permissions",
                              "Bitrix inbound-webhook scopes and outbound events the backend needs, with a live check.",
                              "application/json", permissions_reference, scopes=CRM_RECORDS_READ,
                              title="Bitrix permissions"))


_register()
