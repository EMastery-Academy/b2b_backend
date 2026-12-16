"""AI tools for the editable journeys and the Google Meet meetings: drafts, two-step live changes, previews."""

from __future__ import annotations

import copy
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest

import app.ai.toolkit.journeys as journey_tools
import app.ai.toolkit.meetings as meeting_tools
from app.ai.toolkit.base import TOOLKIT, AiAdmin, ToolContext
from app.core.config import Settings
from app.core.mcp.toolkit import Risk, run_tool
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.messaging.infrastructure.b2b_emails import MESSAGES
from app.modules.sales.application.journey_flows import JourneyDesk
from app.modules.sales.domain import journey_edit
from app.modules.sales.domain import journey_flows as jf
from app.modules.sales.domain.whatsapp_catalog import CATALOG
from app.modules.sales.presentation import journeys_router, meetings_router
from tests.unit.sales.test_journey_flows import Store
from tests.unit.sales.test_meetings import EBRAHIM, REP, World

pytestmark = pytest.mark.anyio
WHATSAPP = {key: tuple(entry.body_params) for key, entry in CATALOG.items()}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _ctx(scopes=frozenset({"*"}), capabilities=frozenset({"publish", "destructive"})) -> ToolContext:
    admin = AiAdmin(UUID(int=1), "admin@example.com", "Admin", "active", frozenset(scopes))
    return ToolContext(admin=admin, session=None, secret="test-secret", token_scopes=frozenset({"*"}),
                       capabilities=capabilities, audit=SimpleNamespace(record=_ignore))


async def _ignore(**_) -> None:
    return None


@asynccontextmanager
async def _no_session():
    yield None


async def ok(name: str, ctx: ToolContext | None = None, **arguments):
    outcome = await run_tool(TOOLKIT, ctx or _ctx(), name, arguments)
    assert outcome.ok, outcome.error
    return outcome.data


async def refused(name: str, ctx: ToolContext | None = None, **arguments) -> dict:
    outcome = await run_tool(TOOLKIT, ctx or _ctx(), name, arguments)
    assert not outcome.ok
    return outcome.error


def errors(key: str, graph: dict) -> list[str]:
    return [i["code"] for i in jf.validate(key, graph, emails=MESSAGES, whatsapp=WHATSAPP) if i["level"] == "error"]


# ------------------------------------------------------------------ registration


def test_registered_with_the_right_gates() -> None:
    ours = {name: item for name, item in TOOLKIT.items() if name.startswith(("journeys.", "meetings."))}
    assert len(ours) == 17
    for name, item in ours.items():
        assert item.scopes == ((SALES_WRITE,) if item.risk is not Risk.READ else (SALES_READ, SALES_WRITE)), name
    assert {n for n, i in ours.items() if i.capability == "publish"} == {"journeys.publish", "journeys.switch"}
    assert {n for n, i in ours.items() if i.capability == "destructive"} == {"meetings.cancel", "meetings.host_disconnect"}


def test_every_route_has_a_tool() -> None:
    """A new journey or meeting endpoint must be offered over MCP too."""
    journeys = {(tuple(r.methods)[0], r.path.split("/journeys")[1]) for r in journeys_router.router.routes}
    assert journeys == {
        ("GET", ""), ("GET", "/catalog"), ("GET", "/{key}"), ("PUT", "/{key}/draft"), ("POST", "/{key}/publish"),
        ("POST", "/{key}/reset"), ("POST", "/{key}/enabled"), ("GET", "/{key}/versions"),
        ("GET", "/{key}/versions/{version}"), ("POST", "/{key}/restore/{version}"), ("POST", "/{key}/simulate"),
        ("GET", "/{key}/runs")}
    assert len(meetings_router.router.routes) == 9  # 8 with a tool + Google's callback


# ------------------------------------------------------------------ edit operations


@pytest.mark.parametrize("key", list(jf.JOURNEYS))
def test_a_step_added_anywhere_keeps_a_journey_valid_and_removing_it_restores_the_order(key: str) -> None:
    graph = jf.default_graph(key)
    before = copy.deepcopy(graph)
    for step in journey_edit.outline(graph):
        for handle in step["next"]:
            added = journey_edit.apply_ops(graph, [{"op": "insert_after", "node": step["id"], "handle": handle, "step": {
                "id": "new", "type": "comment", "props": {"text": "x"}}}])
            assert errors(key, added) == [], (step["id"], handle)
            back = journey_edit.apply_ops(added, [{"op": "remove", "node": "new"}])
            assert {s["id"]: s["next"] for s in journey_edit.outline(back)} == {
                s["id"]: s["next"] for s in journey_edit.outline(graph)}
    assert graph == before  # never edits the caller's graph


def test_set_branch_and_link() -> None:
    graph = journey_edit.apply_ops(jf.default_graph("won"), [
        {"op": "insert_after", "node": "start", "step": {"id": "vip", "type": "condition", "props": {
            "check": "has_tag", "value": "SA-Won"}}},
        {"op": "insert_after", "node": "vip", "handle": "yes", "step": {"type": "task", "props": {
            "title": "Call", "description": "now", "to": "rep", "due_hours": 4}}},
        {"op": "set", "node": "step-1", "props": {"due_hours": 8, "description": None}},
        {"op": "link", "node": "vip", "handle": "no", "to": "note"},
    ])
    assert errors("won", graph) == []
    steps = {s["id"]: s for s in journey_edit.outline(graph)}
    assert steps["step-1"]["props"] == {"title": "Call", "to": "rep", "due_hours": 8}
    assert steps["vip"]["next"] == {"yes": "step-1", "no": "note"}


@pytest.mark.parametrize(("op", "message"), [
    ({"op": "explode"}, "op must be one of"),
    ({"op": "set", "node": "nope", "props": {"a": 1}}, "no step 'nope'"),
    ({"op": "remove", "node": "start"}, "start cannot be removed"),
    ({"op": "link", "node": "start", "handle": "yes", "to": "end"}, "no exit 'yes'"),
    ({"op": "link", "node": "start"}, "`to`"),
    ({"op": "insert_after", "node": "start", "step": {"type": "trigger"}}, "step.type"),
    ({"op": "insert_after", "node": "start", "step": {"id": "end", "type": "exit"}}, "already used"),
    ({"op": "set", "node": "start", "props": {"a": 1}, "graph": {}}, "unknown field"),
])
def test_bad_operations_name_the_spot(op: dict, message: str) -> None:
    with pytest.raises(journey_edit.JourneyEditError, match=message) as error:
        journey_edit.apply_ops(jf.default_graph("won"), [op])
    assert error.value.as_issue()["path"] == "/ops/0"


def test_a_broken_saved_draft_is_readable_and_gives_a_clear_error() -> None:
    broken = {"nodes": [{"id": "a"}, {"type": "wait"}, 3], "edges": [{}]}
    assert [s["id"] for s in journey_edit.outline(broken)] == ["a"]
    with pytest.raises(journey_edit.JourneyEditError, match="damaged"):
        journey_edit.apply_ops(broken, [{"op": "link", "node": "a", "to": None}])


# ------------------------------------------------------------------ journeys


@pytest.fixture
def desk(monkeypatch) -> JourneyDesk:
    desk = JourneyDesk(Store(), Settings(_env_file=None))

    async def build(session, settings):
        return desk

    monkeypatch.setattr(journeys_router, "desk", build)
    monkeypatch.setattr(journey_tools, "_session", _no_session)
    return desk


async def test_edit_publish_and_reset_a_journey(desk: JourneyDesk) -> None:
    journey = await ok("journeys.get", key="registered")
    wait = next(s for s in journey["steps"] if s["type"] == "wait")
    assert journey["live_steps"] is None and "draft" not in journey
    ops = [{"op": "set", "node": wait["id"], "props": {"amount": 6, "unit": "hours"}}]

    tried = await ok("journeys.edit", key="registered", base_revision=0, ops=ops)
    assert tried["saved"] is False and tried["valid"] and (await desk.get("registered"))["draft_revision"] == 0
    saved = await ok("journeys.edit", key="registered", base_revision=0, ops=ops, dry_run=False)
    assert saved["saved"] and saved["draft_revision"] == 1
    assert (await ok("journeys.get", key="registered"))["live_steps"] is not None  # customers still get the old one

    assert (await refused("journeys.publish", key="registered", dry_run=False))["code"] == "confirm_required"
    plan = await ok("journeys.publish", key="registered")
    assert plan["has_changes"] and plan["confirm_token"]
    done = await ok("journeys.publish", key="registered", dry_run=False, confirm_token=plan["confirm_token"], note="n")
    assert done["published_version"] == 1
    assert [v["version"] for v in (await ok("journeys.versions", key="registered"))["versions"]] == [1]
    live = await ok("journeys.versions", key="registered", version=1)
    assert next(s for s in live["steps"] if s["id"] == wait["id"])["props"]["amount"] == 6

    await ok("journeys.restore", key="registered", version=0, base_revision=1)
    plan = await ok("journeys.switch", key="registered", action="reset")
    assert (await desk.get("registered"))["customized"]
    await ok("journeys.switch", key="registered", action="reset", dry_run=False, confirm_token=plan["confirm_token"])
    assert not (await desk.get("registered"))["customized"]


async def test_a_token_is_only_good_for_what_was_shown(desk: JourneyDesk) -> None:
    ops = [{"op": "insert_after", "node": "start", "step": {"type": "comment", "props": {"text": "a"}}}]
    await ok("journeys.edit", key="won", base_revision=0, ops=ops, dry_run=False)
    plan = await ok("journeys.publish", key="won")
    await ok("journeys.edit", key="won", base_revision=1, ops=ops, dry_run=False)  # edited after the dry run
    error = await refused("journeys.publish", key="won", dry_run=False, confirm_token=plan["confirm_token"])
    assert error["code"] == "invalid_input" and (await desk.get("won"))["published_version"] is None
    off = await ok("journeys.switch", key="won", action="off")
    error = await refused("journeys.switch", key="won", action="reset", dry_run=False, confirm_token=off["confirm_token"])
    assert error["code"] == "invalid_input" and (await desk.get("won"))["enabled"]
    await ok("journeys.switch", key="won", action="off", dry_run=False, confirm_token=off["confirm_token"])
    assert not (await desk.get("won"))["enabled"]


async def test_publishing_needs_the_capability_and_edits_need_the_current_revision(desk: JourneyDesk) -> None:
    plain = _ctx(capabilities=frozenset())
    assert (await refused("journeys.publish", plain, key="won"))["code"] == "capability_required"
    assert (await refused("journeys.edit", _ctx(scopes={SALES_READ}), key="won", base_revision=0,
                          ops=[{"op": "remove", "node": "note"}]))["code"] == "forbidden"
    stale = await refused("journeys.edit", key="won", base_revision=4, ops=[{"op": "remove", "node": "note"}])
    assert stale["code"] == "conflict" and stale["current_revision"] == 0
    assert (await refused("journeys.edit", key="won", base_revision=0))["code"] == "invalid_input"


async def test_an_unknown_message_is_never_saved(desk: JourneyDesk) -> None:
    out = await ok("journeys.edit", key="won", base_revision=0, dry_run=False, ops=[
        {"op": "insert_after", "node": "start", "step": {"type": "whatsapp", "props": {"template": "made_up"}}}])
    assert out["saved"] is False and [i["code"] for i in out["issues"]] == ["unknown_whatsapp"]
    assert (await desk.get("won"))["draft_revision"] == 0


async def test_simulate_a_version_and_runs(desk: JourneyDesk) -> None:
    moved = await ok("journeys.simulate", key="meeting", version=0, moved=True, meeting_in_hours=2)
    assert "meeting_moved" in [s.get("detail") for s in moved["steps"]]
    assert (await ok("journeys.runs", key="meeting")) == {"key": "meeting", "runs": []}


async def test_reference_and_prompts(desk: JourneyDesk) -> None:
    from app.ai.mcp.prompts import PROMPTS
    from app.ai.mcp.resources import EXTRA

    resource = next(r for r in EXTRA if r.uri == "b2b://reference/journeys")
    reference = json.loads(await resource.reader())
    assert set(reference["step_settings"]) == set(jf.NODE_TYPES) - {"trigger"}  # a new step type needs a line here
    assert len(reference["journeys"]) == 8 and reference["whatsapp"] and reference["emails"]
    prompts = {p.name: p for p in PROMPTS}
    assert "X" in prompts["edit-sales-journey"].template.format(change="X")
    assert "Sara" in prompts["schedule-meeting"].template.format(customer="Sara", when="Sunday")


def test_the_guide_names_every_tool() -> None:
    from app.ai.mcp.resources import GUIDE_DIR

    guide = (GUIDE_DIR / "operations.md").read_text(encoding="utf-8")
    for name in TOOLKIT:
        if name.startswith(("journeys.", "meetings.")):
            assert name.replace(".", "_") in guide, name


# ------------------------------------------------------------------ meetings


@pytest.fixture
def world(monkeypatch) -> World:
    world = World()
    monkeypatch.setattr(meetings_router, "service", lambda session, settings, **_: world.service)
    monkeypatch.setattr(meeting_tools, "crm_db", _no_session)
    return world


def _at(hours: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).replace(second=0, microsecond=0).isoformat()


async def test_schedule_move_and_cancel_are_two_steps(world: World) -> None:
    await world.connect(REP)
    wanted = {"entity": "lead", "bitrix_id": 501, "start": _at(48)}
    plan = await ok("meetings.schedule", **wanted)
    assert plan["host_user_id"] == REP and plan["customer_has_email"] and world.meetings.rows == {}
    other = await refused("meetings.schedule", **{**wanted, "start": _at(50)}, dry_run=False, confirm_token=plan["confirm_token"])
    assert other["code"] == "invalid_input" and world.meetings.rows == {}
    meeting = await ok("meetings.schedule", **wanted, dry_run=False, confirm_token=plan["confirm_token"])
    assert meeting["meet_link"] and len(world.meetings.rows) == 1

    move = {"meeting_id": meeting["meeting_id"], "start": _at(72), "revision": meeting["revision"]}
    plan = await ok("meetings.reschedule", **move)
    assert plan["now"]["start_at"] == meeting["start_at"] and plan["start_at"] != meeting["start_at"]
    stale = await refused("meetings.reschedule", **{**move, "revision": meeting["revision"] + 5})
    assert stale["code"] == "conflict" and stale["current_revision"] == meeting["revision"]
    moved = await ok("meetings.reschedule", **move, dry_run=False, confirm_token=plan["confirm_token"])
    assert moved["start_at"] != meeting["start_at"]

    plan = await ok("meetings.cancel", meeting_id=meeting["meeting_id"], notify=False)
    assert world.meetings.rows[meeting["meeting_id"]]["status"] == "scheduled"
    loud = await refused("meetings.cancel", meeting_id=meeting["meeting_id"], dry_run=False, confirm_token=plan["confirm_token"])
    assert loud["code"] == "invalid_input"  # shown as silent, so it cannot be confirmed as a notice
    gone = await ok("meetings.cancel", meeting_id=meeting["meeting_id"], notify=False, dry_run=False,
                    confirm_token=plan["confirm_token"])
    assert gone["status"] == "cancelled" and world.starter.notices == []


async def test_a_dry_run_reports_why_a_meeting_cannot_be_scheduled(world: World) -> None:
    wanted = {"entity": "lead", "bitrix_id": 501, "start": _at(48)}
    assert "connected Google" in (await refused("meetings.schedule", **wanted))["message"]
    await world.connect(EBRAHIM)
    assert (await ok("meetings.schedule", **wanted))["host_user_id"] == EBRAHIM
    assert "passed" in (await refused("meetings.schedule", **{**wanted, "start": _at(-2)}))["message"]


async def test_connect_and_disconnect_a_host(world: World, monkeypatch) -> None:
    link = await ok("meetings.host_connect", crm_user_id=REP)
    assert link["url"].startswith("http") and link["valid_minutes"] == 10 and REP not in world.meetings.hosts
    await world.connect(REP)

    async def accounts(**_):
        hosts = [{"crm_user_id": REP, "google_email": "h@x.y", "status": "connected", "connected_at": "t"}]
        return {"hosts": hosts}

    async def meetings(**_):
        return [{}, {}]

    monkeypatch.setattr(meetings_router, "google_accounts", accounts)
    monkeypatch.setattr(meetings_router, "list_meetings", meetings)
    plan = await ok("meetings.host_disconnect", crm_user_id=REP)
    assert plan["upcoming_meetings"] == 2 and REP in world.meetings.hosts
    await ok("meetings.host_disconnect", crm_user_id=REP, dry_run=False, confirm_token=plan["confirm_token"])
    assert REP not in world.meetings.hosts
    assert (await refused("meetings.host_disconnect", crm_user_id=EBRAHIM))["code"] == "not_found"
