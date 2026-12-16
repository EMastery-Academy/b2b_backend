"""The editable Sales Academy journeys (`/admin/crm/journeys/*`): what is sent to a customer, and when.

Reads: the eight journeys, one journey's steps, its history, the customers in it, a dry run. Draft writes:
edit the steps, bring back an older version. Publishing, switching and resetting reach every customer who
enters afterwards, so they are PUBLISH and two steps (dry run → confirm_token), like `flows.publish`.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import Field, model_validator

from app.ai.toolkit._routes import call, fingerprint
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.sales.domain import journey_edit
from app.modules.sales.domain import journey_flows as jf

READ = (SALES_READ, SALES_WRITE)
WRITE = (SALES_WRITE,)
Key = Literal["registered", "meeting", "noshow", "attended", "quote", "won", "no_answer", "nurture"]


def _r():  # type: ignore[no-untyped-def]
    from app.modules.sales.presentation import journeys_router

    return journeys_router


def _session():  # type: ignore[no-untyped-def]
    from app.modules.sales.infrastructure.database import crm_session

    return crm_session()


async def _desk(session: Any) -> Any:
    return await _r().desk(session, get_settings())


def _errors(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [issue for issue in issues if issue.get("level") == "error"]


# ------------------------------------------------------------------ reads


class NoInput(Input):
    pass


@tool("journeys.list", title="Sales journeys", scopes=READ)
async def list_journeys(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """The eight customer journeys (registered, meeting, noshow, attended, quote, won, no_answer, nurture):
    when each starts and stops, on/off, changed by staff or built in, and customers in it now."""
    async with _session() as session:
        return await call(_r().list_journeys(_=ctx.user, session=session, settings=get_settings()))


class JourneyIn(Input):
    key: Key
    graph: bool = Field(default=False, description="Also return the raw draft and published graphs (journeys_edit "
                                                   "with `graph` needs them; its `ops` do not)")


@tool("journeys.get", title="One sales journey", scopes=READ)
async def get_journey(ctx: ToolContext, data: JourneyIn) -> dict[str, Any]:
    """A journey's steps in order with their settings and where each exit leads: `steps` is the draft,
    `live_steps` what customers get now (only when they differ). Also the draft's problems and
    `draft_revision`, which every edit needs."""
    async with _session() as session:
        out = await call(_r().get_journey(key=data.key, _=ctx.user, session=session, settings=get_settings()))
    draft, live = out.pop("draft"), out.pop("published")
    out["steps"] = journey_edit.outline(draft)
    out["live_steps"] = journey_edit.outline(live) if draft != live else None
    if data.graph:
        out["draft"], out["published"] = draft, live
    return out


class SimulateIn(Input):
    key: Key
    version: int | None = Field(default=None, ge=0, description="A published version (0 = built in). Default: the draft")
    graph: dict[str, Any] | None = Field(default=None, description="A graph that is not saved yet")
    moved: bool = Field(default=False, description="meeting: the customer already had a meeting and it was moved")
    level: int = Field(default=1, ge=1, le=3, description="no_answer: which attempt")
    is_deal: bool = False
    meeting_in_hours: float = Field(default=72, ge=0, le=24 * 90, description="meeting: how far away the meeting is")
    tags: list[str] = Field(default_factory=list, max_length=20, description="Tags the customer already has")

    @model_validator(mode="after")
    def _one_source(self) -> SimulateIn:
        if self.version is not None and self.graph is not None:
            raise ValueError("give version or graph, not both")
        return self


@tool("journeys.simulate", title="Dry run of a journey", scopes=READ)
async def simulate_journey(ctx: ToolContext, data: SimulateIn) -> dict[str, Any]:
    """What a customer who never answers would get, with each step's hours from the start. Nothing is sent.
    Follow-ups also wait for working hours and for the one-a-day limit, which the hours here leave out."""
    graph = data.graph
    async with _session() as session:
        deps = {"_": ctx.user, "session": session, "settings": get_settings()}
        if data.version is not None:
            graph = (await call(_r().journey_version(key=data.key, version=data.version, **deps)))["graph"]
        body = _r().SimulateIn(graph=graph, **data.model_dump(exclude={"key", "version", "graph"}))
        return await call(_r().simulate_journey(body=body, key=data.key, **deps))


class VersionsIn(Input):
    key: Key
    version: int | None = Field(default=None, ge=0, description="One version's steps (0 = built in); omit for the history")


@tool("journeys.versions", title="Journey publish history", scopes=READ)
async def journey_versions(ctx: ToolContext, data: VersionsIn) -> dict[str, Any]:
    """Who published a journey, when and with what note, or the steps of one version (0 = the built-in one)."""
    async with _session() as session:
        deps = {"_": ctx.user, "session": session, "settings": get_settings()}
        if data.version is None:
            return {"key": data.key, "versions": await call(_r().journey_versions(key=data.key, **deps))}
        graph = (await call(_r().journey_version(key=data.key, version=data.version, **deps)))["graph"]
    return {"key": data.key, "version": data.version, "steps": journey_edit.outline(graph)}


class RunsIn(Input):
    key: Key
    limit: int = Field(default=50, ge=1, le=200)


@tool("journeys.runs", title="Customers in a journey", scopes=READ)
async def journey_runs(ctx: ToolContext, data: RunsIn) -> dict[str, Any]:
    """Customers in this journey, newest activity first: the step each one is at, when the next step is due,
    and why it stopped (`detail`). Use it to answer "why did this customer not get the message?"."""
    async with _session() as session:
        return {"key": data.key, "runs": await call(_r().journey_runs(
            key=data.key, limit=data.limit, _=ctx.user, session=session, settings=get_settings()))}


# ------------------------------------------------------------------ draft writes


class JourneyEditIn(Input):
    key: Key
    base_revision: int = Field(ge=0, description="`draft_revision` from journeys_get")
    ops: list[dict[str, Any]] | None = Field(
        default=None, min_length=1, max_length=journey_edit.MAX_OPS,
        description="Small edits, applied in order: set, insert_after, remove, link. See b2b://reference/journeys → edit_ops")
    graph: dict[str, Any] | None = Field(default=None, description="Or the whole graph (journeys_get with graph=true)")
    dry_run: bool = Field(default=True, description="true only checks the result and shows the timeline")

    @model_validator(mode="after")
    def _one_change(self) -> JourneyEditIn:
        if (self.ops is None) == (self.graph is None):
            raise ValueError("give ops or graph (one of them)")
        return self


@tool("journeys.edit", title="Edit a sales journey", scopes=WRITE, risk=Risk.WRITE)
async def edit_journey(ctx: ToolContext, data: JourneyEditIn) -> dict[str, Any]:
    """Change the draft of a journey: what it sends and when. Customers are not affected until
    `journeys_publish`. Run with dry_run=true first and show the timeline and problems. Stopping on a reply,
    unsubscribe, booking or stage change and the one-follow-up-WhatsApp-a-day limit always apply and are not
    steps. A message's text is edited with `whatsapp_message_edit` or `emails_save_draft`, not here."""
    async with _session() as session:
        desk = await _desk(session)
        deps = {"session": session, "settings": get_settings()}
        graph = data.graph
        if data.ops is not None:
            current = await call(_r().get_journey(key=data.key, _=ctx.user, **deps))
            if current["draft_revision"] != data.base_revision:
                raise ToolError("conflict", "The journey changed since you read it; read it again",
                                current_revision=current["draft_revision"])
            try:
                graph = journey_edit.apply_ops(current["draft"], data.ops)
            except journey_edit.JourneyEditError as exc:
                raise ToolError("invalid_input", str(exc), issues=[exc.as_issue()]) from exc
        # Size and shape first; then every check, including the emails and WhatsApp messages that exist.
        simulation = await call(_r().simulate_journey(body=_r().SimulateIn(graph=graph), key=data.key, _=ctx.user, **deps))
        issues = desk.issues(data.key, graph)
        result = {"issues": issues, "timeline": simulation["steps"]}
        if data.dry_run or _errors(issues):
            return {"saved": False, "valid": not _errors(issues), **result,
                    "steps": journey_edit.outline(graph) if not _errors(issues) else None}
        saved = await call(_r().save_journey_draft(
            body=_r().DraftIn(graph=graph, base_revision=data.base_revision), key=data.key, admin=ctx.user, **deps))
    ctx.record("journeys.draft_saved", "journey", data.key, {"revision": data.base_revision},
               {"revision": saved["draft_revision"], "ops": [op.get("op") for op in data.ops or []] or None})
    return {"saved": True, "valid": True, "draft_revision": saved["draft_revision"], **result,
            "next": "journeys_publish (dry run first) makes it live"}


class RestoreIn(Input):
    key: Key
    version: int = Field(ge=0, description="From journeys_versions; 0 = the built-in steps")
    base_revision: int = Field(ge=0, description="`draft_revision` from journeys_get")


@tool("journeys.restore", title="Restore a journey version into the draft", scopes=WRITE, risk=Risk.WRITE)
async def restore_journey(ctx: ToolContext, data: RestoreIn) -> dict[str, Any]:
    """Copy an older version into the draft, replacing it. Publish it afterwards to make it live."""
    async with _session() as session:
        saved = await call(_r().restore_journey(
            body=_r().RevisionIn(base_revision=data.base_revision), key=data.key, version=data.version, admin=ctx.user,
            session=session, settings=get_settings()))
    ctx.record("journeys.restored", "journey", data.key, {"revision": data.base_revision},
               {"revision": saved["draft_revision"], "version": data.version})
    return saved


# ------------------------------------------------------------------ live changes (two steps)


class PublishIn(Input):
    key: Key
    note: str | None = Field(default=None, max_length=300, description="Shown in the history")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("journeys.publish", title="Publish a sales journey", scopes=WRITE, risk=Risk.PUBLISH)
async def publish_journey(ctx: ToolContext, data: PublishIn) -> dict[str, Any]:
    """Make the draft live for customers who enter the journey from now on; those already in it finish their
    version. Two steps: dry_run=true shows the steps, the timeline and a confirm_token; after the user agrees,
    call again with dry_run=false and the token within five minutes. Refused while the draft has errors."""
    async with _session() as session:
        deps = {"session": session, "settings": get_settings()}
        journey = await call(_r().get_journey(key=data.key, _=ctx.user, **deps))
        errors, target = _errors(journey["issues"]), f"journey:{data.key}:publish"
        if data.dry_run:
            simulation = await call(_r().simulate_journey(body=_r().SimulateIn(), key=data.key, _=ctx.user, **deps))
            return {
                "dry_run": True, "key": data.key, "title": journey["title"], "enabled": journey["enabled"],
                "has_changes": journey["has_changes"], "draft_revision": journey["draft_revision"],
                "published_version": journey["published_version"], "steps": journey_edit.outline(journey["draft"]),
                "timeline": simulation["steps"], "issues": journey["issues"],
                "confirm_token": None if errors else ctx.confirm_token(target, journey["draft_revision"]),
            }
        ctx.check_confirm(data.confirm_token, target, journey["draft_revision"])
        out = await call(_r().publish_journey(
            body=_r().PublishIn(base_revision=journey["draft_revision"], note=data.note), key=data.key, admin=ctx.user, **deps))
    ctx.record("journeys.published", "journey", data.key, {"version": journey["published_version"]},
               {"version": out["published_version"], "note": data.note})
    return {"dry_run": False, "key": data.key, **out}


class JourneySwitchIn(Input):
    key: Key
    action: Literal["on", "off", "reset"] = Field(description="reset = back to the built-in steps")
    dry_run: bool = True
    confirm_token: str | None = None


_EFFECT = {
    "on": "New customers enter this journey again. Customers it stopped while it was off do not resume.",
    "off": "Nobody enters this journey, and customers in it stop before their next step and do not resume.",
    "reset": "New customers get the built-in steps and the draft is discarded. Published versions stay in the history.",
}


@tool("journeys.switch", title="Turn a journey on or off, or reset it", scopes=WRITE, risk=Risk.PUBLISH)
async def switch_journey(ctx: ToolContext, data: JourneySwitchIn) -> dict[str, Any]:
    """Turn a journey on or off, or go back to its built-in steps. Two steps: dry_run=true says what changes
    and how many customers are in it now, then call again with dry_run=false and the confirm_token."""
    async with _session() as session:
        deps = {"session": session, "settings": get_settings()}
        journey = await call(_r().get_journey(key=data.key, _=ctx.user, **deps))
        target = f"journey:{data.key}:{data.action}"
        revision = fingerprint(journey["enabled"], journey["draft_revision"], journey["published_version"])
        before = {"enabled": journey["enabled"], "published_version": journey["published_version"]}
        if data.dry_run:
            return {"dry_run": True, "key": data.key, "title": journey["title"], "action": data.action, "now": before,
                    "runs_active": journey["runs_active"], "effect": _EFFECT[data.action],
                    "confirm_token": ctx.confirm_token(target, revision)}
        ctx.check_confirm(data.confirm_token, target, revision)
        if data.action == "reset":
            await call(_r().reset_journey(body=_r().RevisionIn(base_revision=journey["draft_revision"]), key=data.key,
                                          admin=ctx.user, **deps))
        else:
            await call(_r().switch_journey(body=_r().EnabledIn(enabled=data.action == "on"), key=data.key,
                                           admin=ctx.user, **deps))
    ctx.record("journeys.switched", "journey", data.key, before, {"action": data.action})
    return {"dry_run": False, "key": data.key, "action": data.action}


# ------------------------------------------------------------------ reference resource and prompt

_STEP_SETTINGS = {
    "send_email": {"template_key": "an `emails` key"},
    "whatsapp": {"template": "a `whatsapp` key; one using meeting_* variables only in a journey with a meeting"},
    "add_tag": {"tag": "one of `tags`"},
    "task": {"title": "1-200 characters", "description": "optional, up to 1000", "to": "rep | manager",
             "due_hours": "1-720 working hours"},
    "comment": {"text": "a note on the Bitrix record, 1-1000 characters"},
    "move_status": {"to": "one of the journey's `moves`; the new status starts its own run, so it ends this one"},
    "start_nurture": {"delay_days": "0-90"},
    "wait": {"amount": "whole number", "unit": "minutes | hours | days",
             "business_hours": "true = the next step waits for working hours"},
    "wait_meeting": {"when": "before | after", "amount": "whole number", "unit": "minutes | hours | days",
                     "exits": "passed = that moment is already gone"},
    "condition": {"check": "has_tag or one of the journey's `checks`",
                  "value": "has_tag: one of `check_tags`; no_answer_level: 1-3; otherwise none"},
    "split": {"percent_a": "1-99, the share of exit a"},
    "exit": {},
}


async def journey_reference() -> str:
    """Everything a journey can contain, for editing without guessing."""
    async with _session() as session:
        catalog = (await _desk(session)).catalog()
    return json.dumps({
        "journeys": [jf.describe(key) for key in jf.JOURNEYS],
        "step_settings": _STEP_SETTINGS,
        "edit_ops": {**journey_edit.OPS, "example": [
            {"op": "set", "node": "<wait step id>", "props": {"amount": 6, "unit": "hours"}},
            {"op": "insert_after", "node": "<step id>", "step": {"type": "task", "props": {
                "title": "Call {company}", "to": "rep", "due_hours": 4}}},
            {"op": "remove", "node": "<step id>"}]},
        **catalog,
        "always_applied": "Stop on a reply, unsubscribe, booking or stage change; one follow-up WhatsApp and one "
                          "marketing email per customer per day; only Meta-approved WhatsApp texts; no self-booking "
                          "links; test recipients only outside production.",
        "publish": "journeys_publish and journeys_switch are two steps (dry run → confirm_token) and need the publish "
                   "capability. Customers already in a journey finish the version they started with.",
    }, ensure_ascii=False, indent=2)


def _register() -> None:
    from app.ai.mcp.prompts import PROMPTS
    from app.ai.mcp.resources import EXTRA
    from app.core.mcp import Prompt, PromptArgument, Resource

    if not any(item.uri == "b2b://reference/journeys" for item in EXTRA):
        EXTRA.append(Resource("b2b://reference/journeys", "journey-reference",
                              "Sales journeys: step types and settings, edit operations, emails, WhatsApp texts and tags.",
                              "application/json", journey_reference, scopes=READ, title="Sales journey reference"))
    if not any(item.name == "edit-sales-journey" for item in PROMPTS):
        PROMPTS.append(Prompt(
            name="edit-sales-journey",
            title="Change a sales journey",
            description="Change what a sales journey sends and when, check it, and ask before it goes live.",
            arguments=(PromptArgument("change", "What should change, e.g. «send the second reminder after 6 hours»", True),),
            template=(
                "Change a Sales Academy customer journey: {change}\n\n"
                "1. Read b2b://reference/journeys, pick the journey with journeys_list and open it with journeys_get.\n"
                "2. If only the wording of a message changes, edit the message (whatsapp_message_edit, or emails_save_draft "
                "and emails_publish) and leave the journey alone.\n"
                "3. Otherwise call journeys_edit with the smallest list of ops and dry_run=true. Show me the old and new "
                "timeline and any problems. Save the draft with dry_run=false.\n"
                "4. Run journeys_publish as a dry run and show me what goes live. Confirm only after I say so."
            ),
            scopes=WRITE,
        ))


_register()
