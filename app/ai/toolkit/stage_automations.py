"""Stage automations: what happens when a Sales Academy lead or deal enters a CRM stage, and attaching new
messages to a stage.

`stage_automations_list` shows, per stage, the built-in journey behaviour (its semantic key, the No Answer
ladder rung) and the custom flows that start there or move records into it. `stage_automations_attach`
builds a **draft** custom flow whose trigger is the stage (`lead:<status id>` / `deal:<stage id>`) with
the steps in order: WhatsApp templates, emails, waits, rep tasks, tags, notes, a move to another stage or
a few field updates. It is validated and simulated first and runs only after `flows_publish` (dry run →
confirm, needs `flows:publish`).

Flows key on the contact's email: a lead without an email cannot start one.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import ConfigDict, Field

from app.ai.toolkit._sales import CRM_RECORDS_READ, crm_db
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import CRM_READ, CRM_WRITE, MARKETING_READ, MARKETING_WRITE

READ = (*CRM_RECORDS_READ, MARKETING_READ, MARKETING_WRITE)
WRITE = (MARKETING_WRITE,)
STAGE_PATTERN = r"^(lead|deal):[A-Za-z0-9_\-]{1,40}(:[A-Za-z0-9_\-]{1,40})?$"


def _marketing_session():  # type: ignore[no-untyped-def]
    from app.modules.marketing.infrastructure.database import marketing_session

    return marketing_session()


async def _flows_by_stage() -> dict[str, list[dict[str, Any]]]:
    """stage key -> custom flows that start there (``starts``) or move records into it (``moves_here``)."""
    from app.modules.marketing.domain import flows as flow_domain
    from app.modules.marketing.infrastructure.flow_repository import FlowRepository

    out: dict[str, list[dict[str, Any]]] = {}
    async with _marketing_session() as session:
        repo = FlowRepository(session)
        for summary in await repo.list():
            row = await repo.get(str(summary["flow_id"])) or {}
            for state in ("published", "draft"):
                graph = row.get(state)
                if not isinstance(graph, dict):
                    continue
                try:
                    g = flow_domain.read(graph)
                except Exception:  # noqa: BLE001 - a broken draft is listed by flows_get, not here
                    continue
                base = {"flow_id": summary["flow_id"], "name": summary["name"], "status": summary["status"],
                        "graph": state}
                trigger = g.props(g.trigger) if g.trigger else {}
                if trigger.get("on") == "stage":
                    out.setdefault(str(trigger.get("value")), []).append({**base, "role": "starts"})
                for node_id, node in g.nodes.items():
                    if node.get("type") == "crm_move":
                        out.setdefault(str(g.props(node_id).get("stage")), []).append(
                            {**base, "role": "moves_here", "step": node_id})
                break  # the published graph when there is one, else the draft
    return out


class ListIn(Input):
    entity: Literal["lead", "deal", "all"] = "all"


@tool("stage_automations.list", title="What runs at each CRM stage", scopes=READ)
async def list_stage_automations(ctx: ToolContext, data: ListIn) -> dict[str, Any]:
    """For every synced lead status and deal stage: its built-in meaning for the journeys (semantic key),
    its No Answer ladder rung (WhatsApp + automatic move), and the custom flows that start there or move
    records into it. Use the `key` (lead:<id> / deal:<id>) with `stage_automations_attach`."""
    return await stage_automations_snapshot(data.entity)


async def stage_automations_snapshot(entity: str = "all") -> dict[str, Any]:
    from app.modules.sales.application.admin_crm import stage_catalog
    from app.modules.sales.domain.no_answer import parse_rungs

    settings = get_settings()
    rungs = parse_rungs(settings.crm_lead_no_answer_status_ids) if settings.crm_no_answer_enabled else []
    ladder: dict[str, str] = {}
    for index, rung in enumerate(rungs):
        nxt = rungs[index + 1][0] if index + 1 < len(rungs) else None
        wait = (f"{settings.crm_no_answer_advance_hours:g} h" if nxt else
                f"{settings.crm_no_answer_nurture_days:g} days")
        then = f"moves to lead:{nxt}" if nxt else "moves to «متردد / Nurturing» (nurture emails + SA-Nurture)"
        for status in rung:
            ladder[f"lead:{status}"] = (f"No Answer {index + 1}: WhatsApp sa_no_answer, then after {wait} "
                                        f"without an answer it {then}")
    stages = await stage_catalog()
    flows_at = await _flows_by_stage()
    rows = []
    for stage in stages:
        if entity != "all" and stage["entity"] != entity:
            continue
        key = stage["key"]
        built_in = []
        if stage.get("semantic_key"):
            built_in.append(f"journey stage «{stage['semantic_key']}» (the lead/deal journey reacts to it)")
        if key in ladder:
            built_in.append(ladder[key])
        rows.append({**stage, "built_in": built_in, "flows": flows_at.get(key, [])})
    return {"stages": rows,
            "note": "Custom flows start only for leads with an email; the built-in journeys run for every "
                    "Sales Academy lead. Publish a draft with flows_publish (dry run first)."}


class Step(Input):
    model_config = ConfigDict(extra="allow")
    type: Literal["whatsapp", "send_email", "wait", "rep_task", "add_tag", "comment", "crm_move", "crm_update"]


class AttachIn(Input):
    stage: str = Field(pattern=STAGE_PATTERN, description="lead:<status id> or deal:<stage id> "
                                                          "(stage_automations_list / crm_stages)")
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    steps: list[Step] = Field(
        min_length=1, max_length=78,
        description='In order. whatsapp {template} (whatsapp_templates; approved only); send_email '
                    '{template_key, branch?}; wait {amount, unit: minutes|hours|days, business_hours?}; rep_task '
                    '{signal}; add_tag {tag}; comment {text}; crm_move {stage: lead:<id>|deal:<id>}; '
                    'crm_update {fields: {title|comments|assignee_id|source_description|amount: value}}')
    exit_tags: list[str] | None = Field(default=None, max_length=20, description="Stop when the contact gets one "
                                                                                 "(default flag:duplicate)")
    reentry: Literal["once", "monthly"] = Field(default="once", description="Run again on a later return to "
                                                                            "the stage (at most monthly)")
    daily_cap: int = Field(default=500, ge=1, le=100000)


@tool("stage_automations.attach", title="Attach messages to a CRM stage", scopes=WRITE, risk=Risk.WRITE)
async def attach(ctx: ToolContext, data: AttachIn) -> dict[str, Any]:
    """Build a draft flow that starts when a Sales Academy lead or deal enters `stage`, with the steps in
    order (e.g. WhatsApp right away, wait 1 day, email, wait 3 days, move to another stage). Validated
    and simulated first, saved only without errors. Nothing runs until `flows_publish` (dry run →
    confirm). Show the user the steps and the simulation before publishing."""
    from app.ai.toolkit.flows import FromTriggerIn, _from_trigger

    from app.modules.sales.application.admin_crm import stage_catalog

    try:
        stages = {row["key"] for row in await stage_catalog()}
    except Exception:  # noqa: BLE001 - the flow validation checks it again
        stages = None
    if stages is not None and data.stage not in stages:
        raise ToolError("invalid_input", f"{data.stage} is not a synced CRM stage; read stage_automations_list "
                                         "(or press «مزامنة مع Bitrix» after adding it in Bitrix)")
    body = FromTriggerIn(name=data.name, description=data.description, steps=[s.model_dump() for s in data.steps],
                         exit_tags=data.exit_tags, reentry=data.reentry, daily_cap=data.daily_cap)
    result = await _from_trigger(ctx, body, "stage", data.stage)
    result["stage"] = data.stage
    return result


def _register() -> None:
    import json

    from app.ai.mcp.resources import EXTRA
    from app.core.mcp import Resource

    async def stage_reference() -> str:
        from app.modules.sales.application.admin_crm import stage_catalog

        return json.dumps({"stages": await stage_catalog(),
                           "format": "lead:<status id> | deal:<stage id>",
                           "edit": "crm_stage_create / crm_stage_update / crm_stage_delete (integrations:admin)"},
                          ensure_ascii=False, indent=2, default=str)

    async def automations_reference() -> str:
        return json.dumps(await stage_automations_snapshot(), ensure_ascii=False, indent=2, default=str)

    if not any(item.uri == "b2b://reference/stages" for item in EXTRA):
        EXTRA.append(Resource("b2b://reference/stages", "crm-stages",
                              "Every synced lead status and deal stage (key, name, pipeline, journey meaning).",
                              "application/json", stage_reference, scopes=(CRM_READ, CRM_WRITE),
                              title="CRM stages"))
    if not any(item.uri == "b2b://reference/stage-automations" for item in EXTRA):
        EXTRA.append(Resource("b2b://reference/stage-automations", "stage-automations",
                              "What runs at each stage: built-in journey meaning, the No Answer ladder, custom flows.",
                              "application/json", automations_reference, scopes=READ, title="Stage automations"))


_register()
