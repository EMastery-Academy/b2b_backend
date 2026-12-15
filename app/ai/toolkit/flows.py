"""Custom marketing flows (`/admin/crm/flows`): the visual automation builder, as tools.

Reads: the builder catalog, built-ins, flows, one flow with its problems, versions, runs, and a
simulation (dry run for a sample contact, no side effects). Writes edit **drafts** only: create (blank,
from a built-in, a copy, or from a tag / segment with a list of steps), save, restore a version.
Publishing and changing a flow's status reach real leads, so they are PUBLISH and two steps (dry run →
confirm_token); publishing needs `flows:publish`.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from app.ai.toolkit._routes import call, dump, fingerprint
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.modules.identity.domain.scopes import FLOWS_PUBLISH, MARKETING_READ, MARKETING_WRITE

READ = (MARKETING_READ, MARKETING_WRITE)
WRITE = (MARKETING_WRITE,)
PUBLISH = (FLOWS_PUBLISH,)
FlowId = Annotated[str, Field(pattern=r"^[a-z0-9]{10,16}$", description="Flow id from flows_list")]


def _session():  # type: ignore[no-untyped-def]
    from app.modules.marketing.infrastructure.database import marketing_session

    return marketing_session()


def _r():  # type: ignore[no-untyped-def]
    from app.modules.marketing.presentation import flow_router

    return flow_router


def _who(ctx: ToolContext) -> str:
    return str(ctx.admin.email or ctx.admin.admin_user_id)


# ------------------------------------------------------------------ reads


class NoInput(Input):
    pass


@tool("flows.catalog", title="Flow builder catalog", scopes=READ)
async def catalog(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """What a flow can contain: step types and their handles, trigger kinds, events, signals, rep tasks,
    condition checks, wait units, reserved tag prefixes, limits, the emails that may be sent (published
    studio documents and ready marketing copy) and the WhatsApp templates. Read this before building."""
    async with _session() as session:
        return dump(await call(_r().flow_catalog(_=ctx.user, session=session)))


@tool("flows.builtins", title="Built-in automations as flows", scopes=READ)
async def builtins(ctx: ToolContext, data: NoInput) -> list[dict[str, Any]]:
    """The built-in automations drawn as flow graphs (read-only; flows_create with from_builtin copies one)."""
    return dump(await call(_r().builtin_flows(_=ctx.user)))


class ListIn(Input):
    include_archived: bool = False


@tool("flows.list", title="Custom flows", scopes=READ)
async def list_flows(ctx: ToolContext, data: ListIn) -> list[dict[str, Any]]:
    """Custom flows with status, draft revision, published version, daily cap and run counts."""
    async with _session() as session:
        return dump(await call(_r().list_flows(include_archived=data.include_archived, _=ctx.user, session=session)))


class FlowIn(Input):
    flow_id: FlowId


@tool("flows.get", title="One flow", scopes=READ)
async def get_flow(ctx: ToolContext, data: FlowIn) -> dict[str, Any]:
    """One flow: its draft graph, the published graph, whether the draft has unpublished changes, the
    problems (`issues`: level error blocks publishing) and run counts. Note `draft_revision` for saves."""
    async with _session() as session:
        return dump(await call(_r().get_flow(flow_id=data.flow_id, _=ctx.user, session=session)))


class ValidateIn(Input):
    graph: dict[str, Any]


@tool("flows.validate", title="Check a flow graph", scopes=READ)
async def validate(ctx: ToolContext, data: ValidateIn) -> dict[str, Any]:
    """Every problem in a graph (without saving it), checked against the emails and WhatsApp templates
    that may be used. `level: error` blocks publishing; warnings do not."""
    from app.modules.marketing.application.flow_builder import graph_issues

    async with _session() as session:
        issues = await graph_issues(session, data.graph)
    return {"issues": issues, "errors": sum(1 for issue in issues if issue.get("level") == "error")}


class SimEvent(Input):
    on: Literal["event", "tag_added", "signal"]
    value: str = Field(min_length=1, max_length=80)
    after_hours: float = Field(ge=0, le=24 * 400)


class SimulateIn(Input):
    flow_id: FlowId
    graph: dict[str, Any] | None = Field(default=None, description="Default: the saved draft")
    tags: list[str] = Field(default_factory=list, max_length=50)
    intent: int = Field(default=0, ge=0, le=1000)
    is_lead: bool = True
    events: list[SimEvent] = Field(default_factory=list, max_length=20)


@tool("flows.simulate", title="Simulate a flow", scopes=READ)
async def simulate(ctx: ToolContext, data: SimulateIn) -> dict[str, Any]:
    """Dry run for a sample contact (tags, intent score, events arriving during the run): the steps it
    would take with hours from the start, and how it ends. No side effects."""
    r = _r()
    body = r.SimulateIn(graph=data.graph, tags=data.tags, intent=data.intent, is_lead=data.is_lead,
                        events=[r.SimulateEvent(**event.model_dump()) for event in data.events])
    async with _session() as session:
        return dump(await call(r.simulate_flow(flow_id=data.flow_id, body=body, _=ctx.user, session=session)))


class VersionsIn(Input):
    flow_id: FlowId
    version: int | None = Field(default=None, ge=1, description="One version's graph; omit for the history")


@tool("flows.versions", title="Flow publish history", scopes=READ)
async def versions(ctx: ToolContext, data: VersionsIn) -> Any:
    """The publish history of a flow, or one published version's graph."""
    async with _session() as session:
        if data.version is not None:
            return await call(_r().flow_version(flow_id=data.flow_id, version=data.version, _=ctx.user, session=session))
        return dump(await call(_r().flow_versions(flow_id=data.flow_id, _=ctx.user, session=session)))


class RunsIn(Input):
    flow_id: FlowId
    status: str | None = Field(default=None, max_length=20)
    limit: int = Field(default=50, ge=1, le=500)


@tool("flows.runs", title="Runs of a flow", scopes=READ)
async def runs(ctx: ToolContext, data: RunsIn) -> list[dict[str, Any]]:
    """Runs of this flow, newest first (one per contact): status, current step, workflow id."""
    async with _session() as session:
        return await call(_r().flow_runs(flow_id=data.flow_id, run_status=data.status, limit=data.limit,
                                         _=ctx.user, session=session))


# ------------------------------------------------------------------ draft writes


class CreateIn(Input):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    from_builtin: str | None = Field(default=None, max_length=40, description="Copy a built-in automation")
    from_flow: str | None = Field(default=None, pattern=r"^[a-z0-9]{10,16}$", description="Copy another flow")


@tool("flows.create", title="New flow", scopes=WRITE, risk=Risk.WRITE)
async def create(ctx: ToolContext, data: CreateIn) -> dict[str, Any]:
    """A new draft flow: blank, a copy of a built-in automation, or a copy of another flow. Nothing runs
    until it is published."""
    r = _r()
    body = r.FlowCreate(**data.model_dump())
    async with _session() as session:
        created = await call(r.create_flow(body=body, admin=ctx.user, session=session))
    ctx.record("flow.created", "crm.flow", created.flow_id, None, {"name": data.name, "ref": data.name})
    return dump(created)


class Step(Input):
    model_config = ConfigDict(extra="allow")
    type: Literal["send_email", "rep_task", "add_tag", "comment", "whatsapp", "wait", "crm_move", "crm_update"]


class FromTriggerIn(Input):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    steps: list[Step] = Field(
        min_length=1, max_length=78,
        description='In order. send_email {template_key, branch?}; rep_task {signal}; add_tag {tag}; comment '
                    '{text}; whatsapp {template}; wait {amount, unit: minutes|hours|days, business_hours?}; '
                    'crm_move {stage: lead:<id>|deal:<id>}; crm_update {fields: {title|comments|assignee_id|'
                    'source_description|amount: value}}')
    exit_tags: list[str] | None = Field(default=None, max_length=20, description="Default: flag:duplicate")
    exit_intent: int | None = Field(default=None, ge=1, le=500)
    reentry: Literal["once", "monthly"] = "once"
    daily_cap: int = Field(default=500, ge=1, le=100000)


class FromTagIn(FromTriggerIn):
    tag: str = Field(pattern=r"^[a-z0-9_-]{1,30}:[a-z0-9_.-]{1,60}$", description="Starts when this tag is added")


class FromSegmentIn(FromTriggerIn):
    segment: str = Field(pattern=r"^S[0-9]{2}$", description="Booking segment S01–S17 (see the flows reference)")


async def _from_trigger(ctx: ToolContext, data: FromTriggerIn, kind: str, value: str) -> dict[str, Any]:
    from app.modules.marketing.application.flow_builder import FlowBuildError, FlowBuilder, Trigger

    async with _session() as session:
        try:
            built = await FlowBuilder(session).from_trigger(
                name=data.name, description=data.description, trigger=Trigger(kind, value),
                steps=[step.model_dump() for step in data.steps], by=_who(ctx), exit_tags=data.exit_tags,
                exit_intent=data.exit_intent, reentry=data.reentry, daily_cap=data.daily_cap)
        except FlowBuildError as exc:
            raise ToolError("validation_failed", str(exc), issues=exc.issues) from exc
    ctx.record("flow.created", "crm.flow", built.flow_id, None,
               {"name": data.name, "trigger": f"{kind}:{value}", "ref": data.name})
    return {"flow_id": built.flow_id, "status": "draft", "issues": built.issues, "simulation": built.simulation,
            "next": "Review the simulation, then flows_publish (dry run first)."}


@tool("flows.create_from_tag", title="New flow from a tag", scopes=WRITE, risk=Risk.WRITE)
async def create_from_tag(ctx: ToolContext, data: FromTagIn) -> dict[str, Any]:
    """Build a draft flow that starts when a tag is added to a contact, with the steps in order. The graph
    is validated and simulated first and is only saved when it has no errors. Nothing runs until published."""
    return await _from_trigger(ctx, data, "tag", data.tag)


@tool("flows.create_from_segment", title="New flow from a segment", scopes=WRITE, risk=Risk.WRITE)
async def create_from_segment(ctx: ToolContext, data: FromSegmentIn) -> dict[str, Any]:
    """Build a draft flow for new leads of a booking segment (S01 hot decision maker, S03 warm, S05
    leadership plan, …; the trigger is the booking with the segment's tags). S08–S10, S12 and S14–S17 are
    not single tag sets: build those from a tag. Validated and simulated first; saved only without errors."""
    return await _from_trigger(ctx, data, "segment", data.segment)


class DraftIn(Input):
    flow_id: FlowId
    graph: dict[str, Any]
    base_revision: int = Field(ge=1, description="draft_revision from flows_get")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    daily_cap: int | None = Field(default=None, ge=1, le=100000)


@tool("flows.save_draft", title="Save a flow draft", scopes=WRITE, risk=Risk.WRITE)
async def save_draft(ctx: ToolContext, data: DraftIn) -> dict[str, Any]:
    """Replace the draft graph (conflict when it changed since `base_revision`). Runs are unaffected
    until the draft is published. Returns the new revision and the problems."""
    r = _r()
    body = r.DraftIn(**data.model_dump(exclude={"flow_id"}))
    async with _session() as session:
        saved = await call(r.save_flow_draft(flow_id=data.flow_id, body=body, admin=ctx.user, session=session))
    ctx.record("flow.draft_saved", "crm.flow", data.flow_id, None, {"revision": saved.draft_revision})
    return dump(saved)


class RestoreIn(Input):
    flow_id: FlowId
    version: int = Field(ge=1)
    base_revision: int = Field(ge=1)


@tool("flows.restore", title="Restore a flow version into the draft", scopes=WRITE, risk=Risk.WRITE)
async def restore(ctx: ToolContext, data: RestoreIn) -> dict[str, Any]:
    """Copy a published version into the draft (publish again to make it live)."""
    r = _r()
    async with _session() as session:
        saved = await call(r.restore_flow_version(flow_id=data.flow_id, version=data.version,
                                                  body=r.RestoreIn(base_revision=data.base_revision),
                                                  admin=ctx.user, session=session))
    ctx.record("flow.restored", "crm.flow", data.flow_id, None, {"version": data.version})
    return dump(saved)


# ------------------------------------------------------------------ publish / status (two steps)


class PublishIn(Input):
    flow_id: FlowId
    note: str | None = Field(default=None, max_length=300)
    dry_run: bool = True
    confirm_token: str | None = None


@tool("flows.publish", title="Publish a flow", scopes=PUBLISH, risk=Risk.PUBLISH)
async def publish(ctx: ToolContext, data: PublishIn) -> dict[str, Any]:
    """Make the current draft live: new runs use it from now on (runs in progress keep their copy).
    Two steps: dry_run=true shows the trigger, the steps, the problems and a confirm_token; call again
    with dry_run=false and the token within five minutes. Refused while the draft has errors."""
    r = _r()
    async with _session() as session:
        flow = dump(await call(r.get_flow(flow_id=data.flow_id, _=ctx.user, session=session)))
        errors = [issue for issue in flow["issues"] if issue.get("level") == "error"]
        target = f"flow:{data.flow_id}:publish"
        if data.dry_run:
            nodes = flow["draft"].get("nodes") or []
            return {
                "dry_run": True, "flow_id": data.flow_id, "name": flow["name"], "status": flow["status"],
                "draft_revision": flow["draft_revision"], "published_version": flow.get("published_version"),
                "trigger": next((n.get("props") for n in nodes if n.get("type") == "trigger"), None),
                "steps": [{"id": n.get("id"), "type": n.get("type"), "props": n.get("props")}
                          for n in nodes if n.get("type") != "trigger"],
                "daily_cap": flow["daily_cap"], "errors": errors,
                "confirm_token": None if errors else ctx.confirm_token(target, flow["draft_revision"]),
            }
        ctx.check_confirm(data.confirm_token, target, flow["draft_revision"])
        published = await call(r.publish_flow(flow_id=data.flow_id,
                                              body=r.PublishIn(base_revision=flow["draft_revision"], note=data.note),
                                              admin=ctx.user, session=session))
    ctx.record("flow.published", "crm.flow", data.flow_id, {"version": flow.get("published_version")},
               {"version": published.published_version, "ref": flow["name"]})
    return dump(published)


class StatusIn(Input):
    flow_id: FlowId
    status: Literal["published", "paused", "archived"] = Field(
        description="published = resume, paused = stop new and running runs at their next step, archived = retire")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("flows.set_status", title="Pause, resume or archive a flow", scopes=PUBLISH, risk=Risk.PUBLISH)
async def set_status(ctx: ToolContext, data: StatusIn) -> dict[str, Any]:
    """Pause, resume or archive a flow (runs stop at their next step). Two steps: dry run, then confirm."""
    r = _r()
    async with _session() as session:
        flow = dump(await call(r.get_flow(flow_id=data.flow_id, _=ctx.user, session=session)))
        target = f"flow:{data.flow_id}:status:{data.status}"
        revision = fingerprint(data.flow_id, flow["status"], data.status)
        if data.dry_run:
            return {"dry_run": True, "flow_id": data.flow_id, "name": flow["name"], "from": flow["status"],
                    "to": data.status, "runs_active": flow.get("runs_active", 0),
                    "confirm_token": ctx.confirm_token(target, revision)}
        ctx.check_confirm(data.confirm_token, target, revision)
        out = await call(r.set_flow_status(flow_id=data.flow_id, body=r.StatusIn(status=data.status),
                                           admin=ctx.user, session=session))
    ctx.record("flow.status", "crm.flow", data.flow_id, {"status": flow["status"]},
               {"status": data.status, "ref": flow["name"]})
    return dump(out)


# ------------------------------------------------------------------ reference resource and prompt


def flow_reference() -> str:
    """Node types, trigger kinds, limits and the segment → tag map, for building flows without guessing."""
    import json

    from app.modules.marketing.application import flow_builder
    from app.modules.marketing.domain import flows

    return json.dumps({
        **flows.catalog(),
        "default_exit_tags": list(flows.DEFAULT_EXIT_TAGS),
        "default_daily_cap": flows.DEFAULT_DAILY_CAP,
        "statuses": list(flows.STATUSES),
        "linear_step_types": list(flow_builder.STEP_TYPES),
        "segments": {code: {"require_tags": list(req), "exclude_tags": list(exc), "label": label}
                     for code, (req, exc, label) in flow_builder.SEGMENT_TAGS.items()},
        "segments_not_by_tags": dict(flow_builder.NOT_BY_TAGS),
        "scope": "Sales Academy leads only (Bitrix is shared with other campaigns).",
        "publish": "flows.publish / flows.set_status are two steps and need flows:publish.",
    }, ensure_ascii=False, indent=2)


def _register() -> None:
    from app.ai.mcp.prompts import PROMPTS
    from app.ai.mcp.resources import EXTRA
    from app.core.mcp import Prompt, PromptArgument, Resource

    if not any(item.uri == "b2b://reference/flows" for item in EXTRA):
        EXTRA.append(Resource("b2b://reference/flows", "flow-reference",
                              "Flow node types, trigger kinds, limits and the segment → tag map.",
                              "application/json", flow_reference, scopes=READ, title="Flow builder reference"))
    if not any(item.name == "build-automation-from-segment" for item in PROMPTS):
        PROMPTS.append(Prompt(
            "build-automation-from-segment",
            "Draft a marketing flow for a segment (S01–S17), check it, and ask before publishing.",
            (PromptArgument("segment", "Segment code, e.g. S03", required=True),
             PromptArgument("goal", "What the automation should achieve", required=False)),
            template=(
                "Build a draft marketing automation for segment {segment} (Sales Academy leads only).\n"
                "Goal: {goal}\n\n"
                "1. Read the resource b2b://reference/flows and call flows.catalog for the emails and WhatsApp "
                "templates that can be sent.\n"
                "2. Call flows.create_from_segment with segment {segment} and a short list of steps "
                "(send_email / whatsapp / wait / rep_task / add_tag / comment). If the segment cannot be a "
                "trigger, say why and propose a tag trigger (flows.create_from_tag) instead.\n"
                "3. Show me the flow, the simulation and any warnings. Fix errors with flows.save_draft and "
                "flows.validate / flows.simulate.\n"
                "4. Do not publish. When I approve, run flows.publish as a dry run and show me what goes "
                "live; confirm only after I say so."
            ),
            title="Build an automation from a segment",
            scopes=WRITE,
            defaults={"goal": "move these leads to a booked consultation"},
        ))


_register()
