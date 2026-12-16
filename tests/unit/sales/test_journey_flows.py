"""Editable journeys: what staff may draw, what the engine keeps whatever they draw, and the editing desk.

That the built-in graphs send exactly what the fixed sequences send is proven by
``test_matrix_journeys.py``, which runs every scenario on both.
"""

import copy
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.core.config import Settings
from app.modules.messaging.infrastructure.b2b_emails import MESSAGES
from app.modules.sales.application.journey_flows import JourneyDesk, JourneyError, email_choices
from app.modules.sales.domain import journey_flows as jf
from app.modules.sales.domain.policies import BusinessCalendar
from app.modules.sales.domain.whatsapp_catalog import CATALOG
from app.modules.sales.infrastructure.journey_repository import JourneyConflict
from app.modules.sales.workflows.journey_flow_workflow import JourneyFlowWorkflow

pytestmark = pytest.mark.anyio
TOL = timedelta(minutes=1)
WHATSAPP = {key: tuple(entry.body_params) for key, entry in CATALOG.items()}


def chain(*steps: tuple[str, str, dict]) -> dict:
    """A one-column graph: start → steps → end."""
    nodes = [{"id": "start", "type": "trigger", "props": {}}]
    nodes += [{"id": i, "type": kind, "props": props} for i, kind, props in steps]
    nodes.append({"id": "end", "type": "exit", "props": {}})
    edges = []
    for n, (a, b) in enumerate(zip(nodes, nodes[1:], strict=False)):
        edges.append({"id": f"e{n}", "source": a["id"], "target": b["id"], "handle": "next"})
        if a["type"] == "wait_meeting":
            edges.append({"id": f"p{n}", "source": a["id"], "target": b["id"], "handle": "passed"})
    return {"schema_version": 1, "nodes": nodes, "edges": edges}


def codes(key: str, graph: dict) -> list[str]:
    return [i["code"] for i in jf.validate(key, graph, emails=MESSAGES, whatsapp=WHATSAPP) if i["level"] == "error"]


# ------------------------------------------------------------------ graphs


@pytest.mark.parametrize("key", list(jf.JOURNEYS))
def test_built_in_graphs_are_valid_and_reach_every_step(key: str) -> None:
    assert jf.validate(key, jf.default_graph(key), emails=MESSAGES, whatsapp=WHATSAPP) == []


def test_dry_run_matches_the_script_timing() -> None:
    def sent(key: str, **sample) -> list[tuple[str, float]]:
        return [(s["detail"], s["at_hours"]) for s in jf.simulate(key, jf.default_graph(key), **sample)["steps"]
                if s["type"] in ("send_email", "whatsapp")]

    assert sent("registered") == [
        ("lead_welcome", 0), ("sa_welcome", 0), ("sa_nobooking_4h", 4), ("nobooking_d1", 24), ("sa_nobooking_d3", 72),
        ("nobooking_video_d5", 120), ("sa_nobooking_d7", 168), ("nobooking_close_d10", 240)]
    assert sent("quote") == [("proposal_sent", 0), ("sa_quote_1h", 1), ("sa_quote_followup", 48), ("proposal_followup", 120),
                             ("sa_quote_final", 240), ("quote_quiet_close_d15", 360)]
    assert sent("meeting", meeting_in_hours=48)[1:] == [
        ("sa_booked_card", 0), ("meeting_reminder_24h", 24), ("sa_reminder_3h", 45), ("sa_reminder_15m", 47.75)]
    # Booked two hours ahead: the 24h and 3h reminders are skipped, not sent late.
    assert sent("meeting", meeting_in_hours=2, moved=True)[1:] == [("meeting_moved", 0), ("sa_reminder_15m", 1.75)]
    assert jf.simulate("no_answer", jf.default_graph("no_answer"), level=2)["steps"][-1]["detail"] == "nurture"


@pytest.mark.parametrize(("key", "step", "code"), [
    ("registered", ("a", "send_email", {"template_key": "internal_nope"}), "unknown_email"),
    ("registered", ("a", "send_email", {"template_key": "meeting_confirmed"}), "needs_meeting"),
    ("registered", ("a", "whatsapp", {"template": "sa_reminder_3h"}), "needs_meeting"),
    ("registered", ("a", "wait_meeting", {"when": "before", "amount": 1, "unit": "hours"}), "needs_meeting"),
    ("registered", ("a", "move_status", {"to": "nurture"}), "not_here"),
    ("registered", ("a", "add_tag", {"tag": "SA-Unsubscribed"}), "bad_journey_tag"),
    ("registered", ("a", "add_tag", {"tag": "SA-Won"}), "bad_journey_tag"),  # once per customer: the engine's
    ("registered", ("a", "comment", {"text": "أهلا {name}"}), "bad_variable"),
    ("registered", ("a", "comment", {"text": "https://emastryacademy.bitrix24.site/a/?b24form_user=1"}), "booking_link"),
    ("registered", ("a", "task", {"title": "اتصل بـ {company}", "due_hours": 0}), "bad_deadline"),
    ("nurture", ("a", "start_nurture", {"delay_days": 7}), "not_here"),
    ("registered", ("a", "wait", {"amount": 200, "unit": "days"}), "bad_wait"),
])
def test_what_staff_cannot_publish(key: str, step: tuple, code: str) -> None:
    assert code in codes(key, chain(step))


def test_a_reminder_must_say_what_happens_when_it_is_too_late() -> None:
    graph = chain(("at", "wait_meeting", {"when": "before", "amount": 1, "unit": "hours"}),
                  ("wa", "whatsapp", {"template": "sa_reminder_3h"}))
    assert codes("meeting", graph) == []
    graph["edges"] = [e for e in graph["edges"] if e["handle"] != "passed"]
    assert codes("meeting", graph) == ["open_exit"]


def test_text_variables_are_filled_and_unknown_braces_survive() -> None:
    assert jf.fill_text("{company} – {meeting} {x}", company="شركة", meeting=None) == "شركة – — {x}"


def test_internal_emails_are_not_offered_and_marketing_copy_is() -> None:
    keys = {c["key"] for c in email_choices(["mkt_welcome", "internal_new_lead"])}
    assert "mkt_welcome" in keys and "lead_welcome" in keys and not {k for k in keys if k.startswith("internal_")}


# ------------------------------------------------------------------ engine


class World:
    def __init__(self) -> None:
        self.steps: list[tuple[str, str, dict, datetime]] = []
        self.gates: list[dict] = []
        self.answers: dict[str, list[dict]] = {}  # node -> gate answers, in order
        self.tags: set[str] = set()
        self.runs: list[dict] = []

    def activities(self) -> list:
        world = self

        @activity.defn(name="crm_step")
        async def crm_step(cmd: dict) -> dict:
            world.steps.append((cmd["step_key"], cmd["action"], cmd, activity.info().current_attempt_scheduled_time))
            if cmd["action"] == "tag" and cmd["params"]["tag"] in world.tags:
                return {"status": "skipped", "detail": "already_tagged"}
            return {"status": "succeeded", "ref": "x"}

        @activity.defn(name="crm_journey_gate")
        async def crm_journey_gate(cmd: dict) -> dict:
            world.gates.append(cmd)
            answers = world.answers.get(cmd["row"]) or []
            return answers.pop(0) if answers else {}

        @activity.defn(name="crm_journey_has_tag")
        async def crm_journey_has_tag(cmd: dict) -> bool:
            return cmd["tag"] in world.tags

        @activity.defn(name="crm_journey_run")
        async def crm_journey_run(cmd: dict) -> None:
            world.runs.append(cmd)

        return [crm_step, crm_journey_gate, crm_journey_has_tag, crm_journey_run]

    def keys(self) -> list[str]:
        return [key for key, *_ in self.steps]

    def at(self, key: str) -> datetime:
        return next(when for k, _, _, when in self.steps if k == key)


async def run(world: World, key: str, graph: dict, drive=None, **spec) -> str:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"journey-{uuid.uuid4()}"
        async with Worker(env.client, task_queue=queue, workflows=[JourneyFlowWorkflow], activities=world.activities()):
            now = await env.get_current_time()
            handle = await env.client.start_workflow(
                JourneyFlowWorkflow.run,
                {"journey": key, "version": 3, "graph": graph, "lead_id": "lead-1", "bitrix_lead_id": 7, "deal_id": None,
                 "entity": "lead", "anchor": now.isoformat(), "time_scale": 1.0, "meeting_minutes": 30, **spec},
                id=f"j-{uuid.uuid4()}", task_queue=queue)
            if drive:
                await drive(handle)
            return await handle.result()


WA = ("wa", "whatsapp", {"template": "sa_nobooking_d3"})
WAIT = ("w", "wait", {"amount": 2, "unit": "days", "business_hours": True})


async def test_staff_timing_is_followed_inside_the_sending_window() -> None:
    world = World()
    graph = chain(("mail", "send_email", {"template_key": "lead_welcome"}), WAIT, WA,
                  ("w2", "wait", {"amount": 90, "unit": "minutes", "business_hours": False}),
                  ("t", "task", {"title": "اتصل بـ {company}", "to": "manager", "due_hours": 4}))
    assert await run(world, "registered", graph) == "completed"
    start = world.at("mail")
    due = BusinessCalendar().next_open(start + timedelta(days=2))
    assert abs(world.at("wa") - due) < TOL
    # The next wait counts from the planned time, not from when the window opened.
    assert abs(world.at("t") - max(due, start + timedelta(days=2, minutes=90))) < TOL
    assert [g["row"] for g in world.gates] == ["wa", "t"]  # nothing is checked before the first wait
    assert world.runs[-1]["status"] == "completed" and world.runs[-1]["version"] == 3


async def test_a_follow_up_stops_on_the_gate_whatever_the_graph_says() -> None:
    world = World()
    world.answers["wa"] = [{"stop": "replied_whatsapp"}]
    assert await run(world, "registered", chain(WAIT, WA)) == "stopped:replied_whatsapp"
    assert world.steps == [] and world.runs[-1]["detail"] == "replied_whatsapp"


async def test_one_follow_up_whatsapp_a_day_holds_the_step_not_the_plan() -> None:
    world = World()
    later = (datetime.now(UTC) + timedelta(days=5)).isoformat()
    world.answers["wa"] = [{"wait_until": later}]
    await run(world, "registered", chain(WAIT, WA))
    assert world.gates[0]["throttled"] is True
    assert abs(world.at("wa") - datetime.fromisoformat(later)) < TOL


async def test_reply_signal_and_cancel_wake_a_sleeping_run() -> None:
    async def reply(handle) -> None:
        await handle.signal(JourneyFlowWorkflow.customer_replied)

    async def cancel(handle) -> None:
        await handle.signal(JourneyFlowWorkflow.cancel)

    world = World()
    assert await run(world, "registered", chain(WAIT, WA), reply) == "stopped:replied"
    assert await run(world, "registered", chain(WAIT, WA), cancel) == "stopped:cancelled"
    assert world.steps == []


async def test_a_reply_does_not_stop_meeting_reminders() -> None:
    world = World()
    meeting = (datetime.now(UTC) + timedelta(days=2)).isoformat()

    async def reply(handle) -> None:
        await handle.signal(JourneyFlowWorkflow.customer_replied)

    assert await run(world, "meeting", jf.default_graph("meeting"), reply, meeting_at=meeting) == "completed"
    assert world.keys()[-1] == "r07-whatsapp"
    assert all(g["throttled"] is False for g in world.gates)  # a reminder cannot wait a day


async def test_late_booking_skips_the_reminders_already_gone() -> None:
    world = World()
    meeting = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    await run(world, "meeting", jf.default_graph("meeting"), meeting_at=meeting, moved=True)
    assert world.keys() == ["r03-email-tag", "r03-email", "r04-moved", "note", "r07-whatsapp"]


async def test_won_and_attended_go_out_once_per_customer() -> None:
    world = World()
    world.tags.add("SA-Won")
    deal = {"entity": "deal", "deal_id": 9}
    assert await run(world, "won", jf.default_graph("won"), **deal) == "stopped:already_sent"
    assert world.keys() == ["once:tag"]
    world.tags.clear()
    assert await run(world, "won", jf.default_graph("won"), **deal) == "completed"
    assert world.keys()[1:] == ["once:tag", "r18-email", "r19-whatsapp", "note"]
    assert {cmd["entity"] for *_, cmd, _ in world.steps} == {"deal"}


async def test_conditions_pick_the_branch() -> None:
    graph = chain(("q", "condition", {"check": "has_tag", "value": "SA-Booked"}), WA)
    graph["edges"] = [e for e in graph["edges"] if e["source"] != "q"] + [
        {"id": "y", "source": "q", "target": "end", "handle": "yes"}, {"id": "n", "source": "q", "target": "wa", "handle": "no"}]
    world = World()
    await run(world, "registered", graph)
    assert world.keys() == ["wa"]
    world = World()
    world.tags.add("SA-Booked")
    await run(world, "registered", graph)
    assert world.keys() == []


# ------------------------------------------------------------------ desk


class Store:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}
        self.history: dict[str, list[dict]] = {}

    def row(self, key: str) -> dict:
        return self.data.setdefault(key, {"enabled": True, "draft": None, "draft_revision": 0, "published": None,
                                          "published_version": None})

    def claim(self, key: str, base: int) -> dict:
        row = self.row(key)
        if row["draft_revision"] != base:
            raise JourneyConflict(row["draft_revision"])
        return row

    async def rows(self):
        return copy.deepcopy(self.data)

    async def get(self, key):
        return copy.deepcopy(self.data.get(key))

    async def save_draft(self, key, graph, *, base_revision, by):
        row = self.claim(key, base_revision)
        row.update(draft=graph, draft_revision=base_revision + 1)
        return base_revision + 1

    async def publish(self, key, graph, *, base_revision, by, note):
        row = self.claim(key, base_revision)
        versions = self.history.setdefault(key, [])
        versions.append({"version": len(versions) + 1, "graph": graph, "note": note})
        row.update(published=graph, published_version=len(versions), draft=graph)
        return len(versions)

    async def reset(self, key, *, base_revision, by):
        self.claim(key, base_revision).update(draft=None, published=None, published_version=None,
                                              draft_revision=base_revision + 1)
        return base_revision + 1

    async def set_enabled(self, key, enabled, *, by):
        self.row(key)["enabled"] = enabled

    async def versions(self, key):
        return list(reversed(self.history.get(key, [])))

    async def version(self, key, version):
        return next((v["graph"] for v in self.history.get(key, []) if v["version"] == version), None)

    async def run_counts(self):
        return {}

    async def runs(self, key, *, limit=50):
        return []


@pytest.fixture
def desk() -> JourneyDesk:
    return JourneyDesk(Store(), Settings(_env_file=None))


async def test_edit_publish_restore_and_reset(desk: JourneyDesk) -> None:
    first = await desk.get("registered")
    assert first["enabled"] and not first["customized"] and first["published_version"] is None and first["issues"] == []
    graph = chain(WAIT, WA)
    saved = await desk.save("registered", graph, base_revision=0, by="a@b.c")
    assert saved == {"draft_revision": 1, "issues": []}
    assert (await desk.get("registered"))["has_changes"] is True
    assert await desk.publish("registered", base_revision=1, by="a@b.c") == 1
    live = await desk.get("registered")
    assert live["customized"] and live["published"] == graph and live["has_changes"] is False
    await desk.restore("registered", 0, base_revision=1, by=None)  # the built-in graph, as a draft
    assert (await desk.get("registered"))["has_changes"] is True
    back = await desk.reset("registered", base_revision=2, by=None)
    assert not back["customized"] and [v["version"] for v in await desk.versions("registered")] == [1]


async def test_stale_saves_and_broken_graphs_are_refused(desk: JourneyDesk) -> None:
    broken = chain(("a", "whatsapp", {"template": "nope"}))
    await desk.save("quote", broken, base_revision=0, by=None)
    with pytest.raises(JourneyError) as invalid:
        await desk.publish("quote", base_revision=1, by=None)
    assert invalid.value.code == "invalid" and invalid.value.issues[0]["node"] == "a"
    with pytest.raises(JourneyError) as stale:
        await desk.save("quote", broken, base_revision=0, by=None)
    assert stale.value.code == "conflict" and stale.value.current == 1
    with pytest.raises(JourneyError):
        await desk.get("nope")
