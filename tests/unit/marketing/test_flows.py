"""Custom flows (visual automation builder): graph validation, dry run, built-ins as graphs, the
generic interpreter on Temporal's time-skipping server, the trigger dispatcher, the gate and step
actions, and the admin API. Port of the B2C backend's tests/unit/crm/test_flows.py."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.modules.marketing.application import flows as flow_app
from app.modules.marketing.application.flows import FlowDispatcher
from app.modules.marketing.domain import flows, intent
from app.modules.marketing.infrastructure.database import get_marketing_session
from app.modules.marketing.infrastructure.flow_repository import FlowConflict
from app.modules.marketing.presentation import flow_router as router
from app.modules.marketing.workflows import activities as acts
from app.modules.marketing.workflows.flow_workflow import FlowRunWorkflow

pytestmark = pytest.mark.anyio


def _graph(nodes, edges):
    return {
        "schema_version": 1,
        "nodes": [{"id": i, "type": t, "props": p, "position": {"x": 0, "y": 0}} for i, t, p in nodes],
        "edges": [{"id": f"e{n}", "source": s, "target": d, "handle": h} for n, (s, h, d) in enumerate(edges)],
    }


TRIGGER = {"on": "event", "value": "lead_created", "exit_tags": ["flag:duplicate"]}


def sample():
    """trigger → email → wait 2d → has pain tag? yes: tag + exit / no: wait for pricing (3d) → task | timeout → exit"""
    return _graph(
        [
            ("t", "trigger", TRIGGER),
            ("m1", "send_email", {"template_key": "mkt_welcome", "branch": "pain"}),
            ("w1", "wait", {"amount": 2, "unit": "days"}),
            ("c1", "condition", {"check": "has_tag", "value": "pain:followup"}),
            ("tag", "add_tag", {"tag": "interest:followup"}),
            ("we", "wait_event", {"on": "signal", "value": "visited_pricing", "timeout_days": 3}),
            ("task", "rep_task", {"signal": "pricing_return"}),
            ("x", "exit", {}),
            ("x2", "exit", {}),
        ],
        [
            ("t", "next", "m1"), ("m1", "next", "w1"), ("w1", "next", "c1"),
            ("c1", "yes", "tag"), ("tag", "next", "x"),
            ("c1", "no", "we"), ("we", "event", "task"), ("we", "timeout", "x2"), ("task", "next", "x2"),
        ],
    )


# ------------------------------------------------------------------ domain


def test_sample_is_valid_and_lists_its_emails():
    assert flows.errors(flows.validate(sample(), emails=["mkt_welcome"])) == []
    assert flows.email_keys(sample()) == ["mkt_welcome"]


def test_every_problem_is_reported():
    g = _graph(
        [
            ("t", "trigger", {"on": "event", "value": "nope"}),
            ("t2", "trigger", TRIGGER),
            ("m", "send_email", {"template_key": "mkt_unpublished"}),
            ("tag", "add_tag", {"tag": "stage:customer"}),
            ("c", "condition", {"check": "has_tag", "value": "x:y"}),
            ("lonely", "wait", {"amount": 400, "unit": "days"}),
        ],
        [("t", "next", "m"), ("m", "next", "tag"), ("tag", "next", "c"), ("c", "yes", "m"), ("m", "bogus", "c")],
    )
    codes = {i["code"] for i in flows.validate(g, emails=["mkt_welcome"])}
    assert {
        "bad_event", "trigger_count", "unpublished_email", "reserved_tag", "bad_wait", "open_exit", "cycle",
        "bad_handle",
    } <= codes
    lonely = sample()
    lonely["nodes"].append({"id": "lonely", "type": "exit", "props": {}})
    assert any(i["code"] == "unreachable" and i["node"] == "lonely" for i in flows.validate(lonely))


def test_validation_of_links():
    g = sample()
    g["edges"].append({"id": "e1", "source": "t", "target": "x", "handle": "next"})  # repeated id
    g["edges"].append({"id": "dup", "source": "t", "target": "x", "handle": "next"})  # exit used twice
    g["edges"].append({"id": "into", "source": "m1", "target": "t", "handle": "next"})
    codes = {i["code"] for i in flows.validate(g)}
    assert {"bad_edge", "double_edge", "into_trigger"} <= codes


def test_open_action_exit_is_only_a_warning():
    g = _graph([("t", "trigger", TRIGGER), ("m", "send_email", {"template_key": "mkt_welcome"})], [("t", "next", "m")])
    issues = flows.validate(g)
    assert flows.errors(issues) == []
    assert any(i["code"] == "open_exit" and i["level"] == "warning" for i in issues)


def test_trigger_matching_and_admission():
    trigger = {"on": "intent", "value": 40, "require_tags": ["stage:lead"], "exclude_tags": ["stage:customer"], "require_lead": True}
    assert flows.matches(trigger, "intent", 45, ["stage:lead"], is_lead=True)
    assert not flows.matches(trigger, "intent", 30, ["stage:lead"], is_lead=True)
    assert not flows.matches(trigger, "intent", 45, ["stage:lead", "stage:customer"], is_lead=True)
    assert not flows.matches(trigger, "intent", 45, ["stage:lead"], is_lead=False)
    assert flows.matches({"on": "tag_added", "value": "pain:x"}, "tag_added", "pain:x", [], is_lead=False)
    assert not flows.matches({"on": "tag_added", "value": "pain:x"}, "event", "pain:x", [], is_lead=False)


def test_stop_reasons_and_split_is_stable():
    assert flows.stop_reason({"exit_tags": ["flag:duplicate"]}, ["flag:duplicate"], 0) == "tag:flag:duplicate"
    assert flows.stop_reason({"exit_intent": 60}, [], 61) == "goal:intent"
    assert flows.stop_reason({"exit_intent": 60}, [], 10) is None
    branch = flows.split_branch("key", "s1", 50)
    assert all(flows.split_branch("key", "s1", 50) == branch for _ in range(5))
    share = sum(flows.split_branch(f"k{i}", "s1", 30) == "a" for i in range(2000)) / 2000
    assert 0.25 < share < 0.35


def test_simulation_paths():
    pain = flows.simulate(sample(), tags=["pain:followup"])
    assert [s["node"] for s in pain["steps"]] == ["t", "m1", "w1", "c1", "tag", "x"]
    assert pain["steps"][1]["detail"] == "mkt_welcome_followup"
    assert pain["ended"] == "exit"

    priced = flows.simulate(sample(), events=[{"on": "signal", "value": "visited_pricing", "after_hours": 60}])
    assert [s["node"] for s in priced["steps"]] == ["t", "m1", "w1", "c1", "we", "task", "x2"]
    assert priced["steps"][5]["at_hours"] == 60

    quiet = flows.simulate(sample())
    assert [s["node"] for s in quiet["steps"]][-2:] == ["we", "x2"]
    assert quiet["hours"] == 48 + 72

    assert flows.simulate(sample(), tags=["flag:duplicate"])["ended"] == "stopped:tag:flag:duplicate"
    assert flows.simulate({"nodes": []})["ended"] == "invalid"


def test_builtins_are_valid_graphs():
    built = flows.builtins()
    assert {b["key"] for b in built} >= {"warm", "onboarding", "pricing_return"}
    for b in built:
        assert flows.errors(flows.validate(b["graph"])) == [], b["key"]
    warm = flows.builtin_graph("warm")
    first_wait = next(n for n in warm["nodes"] if n["type"] == "wait")
    assert first_wait["props"]["amount"] == 12 and first_wait["props"]["unit"] == "days"
    assert flows.trigger_props(warm)["require_tags"] == ["time:3months"]


# ------------------------------------------------------------------ workflow (time-skipping)


class Contact:
    def __init__(self, *, tags=(), is_lead=True, status="published", cap_once=False):
        self.tags = list(tags)
        self.is_lead = is_lead
        self.status = status
        self.cap_once = cap_once
        self.steps: list[tuple[str, str, dict, str, int]] = []
        self.runs: list[dict] = []

    def activities(self):
        contact = self

        @activity.defn(name="crm_flow_gate")
        async def gate(cmd: dict) -> dict:
            if contact.status != "published":
                return {"stop": f"flow_{contact.status}"}
            reason = flows.stop_reason(cmd["trigger"], contact.tags, 0)
            if reason:
                return {"stop": reason}
            if cmd["capped"] and contact.cap_once:
                contact.cap_once = False
                return {"wait_until": (activity.info().current_attempt_scheduled_time + timedelta(days=1)).isoformat()}
            target = {"entity": "lead", "bitrix_id": 7} if contact.is_lead else None
            return {"tags": list(contact.tags), "intent": 0, "is_lead": contact.is_lead, "target": target}

        @activity.defn(name="crm_step")
        async def step(cmd: dict) -> dict:
            contact.steps.append((cmd["step_key"], cmd["action"], cmd["params"], cmd["entity"], cmd["bitrix_id"]))
            return {"status": "succeeded"}

        @activity.defn(name="crm_marketing_run")
        async def run(cmd: dict) -> None:
            contact.runs.append(cmd)

        return [gate, step, run]


def _spec(graph) -> dict:
    return {
        "flow_id": "abcdef123456", "version": 1, "graph": graph, "email": "lead@example.com",
        "email_key": intent.email_key("lead@example.com"), "lead_id": str(uuid.uuid4()), "anchor": "2026-01-01T00:00:00+00:00",
        "time_scale": 1.0,
    }


async def _run(contact: Contact, graph, *, during=None) -> str:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"crm-flow-{uuid.uuid4()}"
        async with Worker(env.client, task_queue=queue, workflows=[FlowRunWorkflow], activities=contact.activities()):
            handle = await env.client.start_workflow(
                FlowRunWorkflow.run, _spec(graph), id=f"crm-flow-test-{uuid.uuid4()}", task_queue=queue
            )
            if during:
                await during(env, handle)
            return await handle.result()


async def test_tag_branch_runs_actions_through_crm_step():
    contact = Contact(tags=["pain:followup"])
    assert await _run(contact, sample()) == "completed"
    assert [(s[0], s[1]) for s in contact.steps] == [("flow:m1", "marketing_email"), ("flow:tag", "marketing_tag")]
    assert contact.steps[0][2]["templates"] == ["mkt_welcome_followup", "mkt_welcome"]
    assert contact.steps[0][2]["automation"] == "flow:abcdef123456"
    assert contact.runs[-1]["status"] == "completed" and contact.runs[-1]["automation"] == "flow:abcdef123456"


async def test_wait_event_takes_the_event_branch_when_signalled():
    contact = Contact()

    async def during(env, handle):
        for _ in range(200):  # the 2-day wait may be pushed into the business window
            if (await handle.query(FlowRunWorkflow.state))["at"] == "we":
                break
            await env.sleep(timedelta(hours=6))
        await handle.signal(FlowRunWorkflow.occurred, {"on": "signal", "value": "visited_pricing"})

    assert await _run(contact, sample(), during=during) == "completed"
    assert [s[0] for s in contact.steps] == ["flow:m1", "flow:task"]
    assert contact.steps[1][1] == "marketing_signal"


async def test_wait_event_times_out():
    contact = Contact()
    assert await _run(contact, sample()) == "completed"
    assert [s[0] for s in contact.steps] == ["flow:m1"]


async def test_paused_flow_stops_and_exit_tag_stops():
    contact = Contact(status="paused")
    assert await _run(contact, sample()) == "stopped:flow_paused"
    assert contact.steps == [] and contact.runs[-1]["status"] == "stopped"
    contact = Contact(tags=["flag:duplicate"])
    assert await _run(contact, sample()) == "stopped:tag:flag:duplicate"


async def test_bitrix_steps_use_the_lead_and_skip_without_one():
    g = _graph(
        [("t", "trigger", TRIGGER), ("n", "comment", {"text": "hello"}), ("w", "whatsapp", {"template": "booking_reminder"}), ("x", "exit", {})],
        [("t", "next", "n"), ("n", "next", "w"), ("w", "next", "x")],
    )
    contact = Contact()
    await _run(contact, g)
    assert [(s[1], s[3], s[4]) for s in contact.steps] == [("comment", "lead", 7), ("whatsapp", "lead", 7)]
    visitor = Contact(is_lead=False)
    await _run(visitor, g)
    assert [s[1] for s in visitor.steps] == ["flow_skip", "flow_skip"]


async def test_capped_email_waits_for_the_next_day():
    contact = Contact(cap_once=True)
    g = _graph([("t", "trigger", TRIGGER), ("m", "send_email", {"template_key": "mkt_welcome"})], [("t", "next", "m")])
    assert await _run(contact, g) == "completed"
    assert [s[0] for s in contact.steps] == ["flow:m"]


# ------------------------------------------------------------------ dispatcher


class FakeCrm:
    def __init__(self):
        self.runs: dict[str, dict] = {}

    async def list_marketing_runs(self, *, automation=None, status=None, email_key=None, limit=100):
        return [
            {"workflow_id": w, **v} for w, v in self.runs.items()
            if (automation is None or v["automation"] == automation) and (status is None or v.get("status", "running") == status)
        ]

    async def upsert_marketing_run(self, workflow_id, **values):
        self.runs[workflow_id] = {"status": "running", **values}


class FakeFlows:
    def __init__(self, live, running=(), starts=0):
        self._live = live
        self._running = list(running)
        self._starts = starts

    async def live(self):
        return self._live

    async def running_for(self, email_key):
        return self._running

    async def starts_since(self, flow_id, since):
        return self._starts


class FakeStarter:
    def __init__(self, fail=False):
        self.fail = fail
        self.started: list[tuple[str, dict]] = []
        self.signals: list[tuple[str, dict]] = []

    async def start_flow(self, workflow_id, spec):
        if self.fail:
            raise RuntimeError("temporal down")
        self.started.append((workflow_id, spec))
        return workflow_id

    async def signal_flow(self, workflow_id, event):
        self.signals.append((workflow_id, event))
        return True


def _settings(**overrides):
    values = {"crm_enabled": True, "crm_marketing_automations_enabled": True, "crm_flows_enabled": True, "crm_time_scale": 1.0}
    values.update(overrides)
    return SimpleNamespace(**values)


LIVE = [{"flow_id": "abcdef123456", "version": 3, "daily_cap": 500, "graph": sample()}]


@pytest.fixture(autouse=True)
def _fresh_cache():
    flow_app.forget_live_flows()
    yield
    flow_app.forget_live_flows()


async def test_matching_event_starts_once_per_contact():
    crm, starter = FakeCrm(), FakeStarter()
    dispatcher = FlowDispatcher(crm, _settings(), starter, FakeFlows(LIVE))
    started = await dispatcher.occurred(email="a@b.co", occurrences=[("event", "lead_created")], tags=[], lead_id="L1")
    key = intent.email_key("a@b.co")
    assert started == [f"crm-flow-abcdef123456-{key[:24]}"]
    assert starter.started[0][1]["version"] == 3 and starter.started[0][1]["graph"] == sample()
    assert crm.runs[started[0]]["automation"] == "flow:abcdef123456"
    assert await dispatcher.occurred(email="a@b.co", occurrences=[("event", "lead_created")], tags=[], lead_id="L1") == []
    assert await dispatcher.occurred(email="b@b.co", occurrences=[("event", "deal_won")], tags=[]) == []


async def test_daily_cap_switch_and_failed_start():
    starter = FakeStarter()
    capped = FlowDispatcher(FakeCrm(), _settings(), starter, FakeFlows(LIVE, starts=500))
    assert await capped.occurred(email="a@b.co", occurrences=[("event", "lead_created")], tags=[]) == []
    off = FlowDispatcher(FakeCrm(), _settings(crm_flows_enabled=False), starter, FakeFlows(LIVE))
    assert await off.occurred(email="a@b.co", occurrences=[("event", "lead_created")], tags=[]) == []
    assert starter.started == []
    crm = FakeCrm()
    failing = FlowDispatcher(crm, _settings(), FakeStarter(fail=True), FakeFlows(LIVE))
    assert await failing.occurred(email="a@b.co", occurrences=[("event", "lead_created")], tags=[]) == []
    (row,) = crm.runs.values()
    assert row["status"] == "pending_start"


async def test_running_runs_get_the_events_they_may_wait_for():
    starter = FakeStarter()
    dispatcher = FlowDispatcher(FakeCrm(), _settings(), starter, FakeFlows([], running=["crm-flow-x-y"]))
    await dispatcher.occurred(email="a@b.co", occurrences=[("signal", "visited_pricing"), ("intent", 40)], tags=[])
    assert starter.signals == [("crm-flow-x-y", {"on": "signal", "value": "visited_pricing"})]


async def test_monthly_reentry_gets_a_month_ref():
    graph = sample()
    graph["nodes"][0]["props"] = {**TRIGGER, "reentry": "monthly"}
    starter = FakeStarter()
    dispatcher = FlowDispatcher(FakeCrm(), _settings(), starter, FakeFlows([{**LIVE[0], "graph": graph}]))
    (workflow_id,) = await dispatcher.occurred(email="a@b.co", occurrences=[("event", "lead_created")], tags=[])
    assert len(workflow_id.rsplit("-", 1)[-1]) == 6


# ------------------------------------------------------------------ admin API


class FakeRepo:
    rows: dict[str, dict] = {}
    stored: dict[tuple[str, int], dict] = {}

    def __init__(self, session=None):
        pass

    async def list(self, *, include_archived=False):
        return [
            {k: v for k, v in r.items() if k not in ("draft", "published")}
            for r in FakeRepo.rows.values() if include_archived or r["status"] != "archived"
        ]

    async def get(self, flow_id):
        return FakeRepo.rows.get(flow_id)

    async def create(self, flow_id, *, name, description, graph, by, source_builtin=None, daily_cap=500):
        FakeRepo.rows[flow_id] = {
            "flow_id": flow_id, "name": name, "description": description, "status": "draft", "draft_revision": 1,
            "published_version": None, "daily_cap": daily_cap, "source_builtin": source_builtin, "draft": graph,
            "published": None, "updated_by": by,
        }

    async def save_draft(self, flow_id, *, graph, base_revision, by, name=None, description=None, daily_cap=None):
        row = FakeRepo.rows[flow_id]
        if row["draft_revision"] != base_revision:
            raise FlowConflict(row["draft_revision"])
        row["draft"], row["draft_revision"] = graph, base_revision + 1
        if name:
            row["name"] = name
        return row["draft_revision"]

    async def publish(self, flow_id, *, base_revision, by, note):
        row = FakeRepo.rows[flow_id]
        if row["draft_revision"] != base_revision:
            raise FlowConflict(row["draft_revision"])
        version = (row["published_version"] or 0) + 1
        FakeRepo.stored[(flow_id, version)] = row["draft"]
        row.update(published_version=version, published=row["draft"], status="published")
        return version

    async def set_status(self, flow_id, status, *, by):
        FakeRepo.rows[flow_id]["status"] = status
        return True

    async def versions(self, flow_id):
        return [{"flow_id": f, "version": v} for (f, v) in FakeRepo.stored if f == flow_id]

    async def version(self, flow_id, version):
        return FakeRepo.stored.get((flow_id, version))


async def fake_studio_documents():
    return [{"template_key": "mkt_welcome", "published_version": 2}, {"template_key": "mkt_draft", "published_version": None}]


class FakeCrmRepo:
    def __init__(self, session=None):
        pass

    async def list_marketing_templates(self):
        return [{"template_key": "mkt_copy", "ready": True, "subject": "Hi"}, {"template_key": "mkt_wip", "ready": False}]

    async def list_marketing_runs(self, *, automation=None, status=None, email_key=None, limit=100):
        return [{"workflow_id": "w1", "automation": automation, "status": "running"}]


def _app(monkeypatch) -> FastAPI:
    monkeypatch.setattr(router, "FlowRepository", FakeRepo)
    monkeypatch.setattr(router, "_studio_documents", fake_studio_documents)
    monkeypatch.setattr(router, "MarketingRepository", FakeCrmRepo)
    monkeypatch.setattr(flow_app, "_sales_catalog", {
        "rep_tasks": lambda: [{"key": "pricing_return", "title": "Pricing now"}],
        "whatsapp": lambda: [{"key": "booking_reminder", "category": "UTILITY"}],
    })
    FakeRepo.rows, FakeRepo.stored = {}, {}
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[router._read] = lambda: SimpleNamespace(email="ops@example.com")
    app.dependency_overrides[router._write] = lambda: SimpleNamespace(email="ops@example.com")
    app.dependency_overrides[get_marketing_session] = lambda: None
    return app


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_catalog_offers_only_sendable_emails(monkeypatch):
    async with _client(_app(monkeypatch)) as c:
        body = (await c.get("/admin/crm/flows/catalog")).json()
    assert [e["key"] for e in body["emails"]] == ["mkt_copy", "mkt_welcome"]
    assert "send_email" in {t["type"] for t in body["node_types"]}
    assert body["whatsapp"] == [{"key": "booking_reminder", "category": "UTILITY"}]
    assert body["rep_tasks"] == [{"key": "pricing_return", "title": "Pricing now"}]


async def test_whatsapp_keys_are_checked_against_the_registered_catalog(monkeypatch):
    g = _graph([("t", "trigger", TRIGGER), ("w", "whatsapp", {"template": "nope"})], [("t", "next", "w")])
    async with _client(_app(monkeypatch)) as c:
        flow_id = (await c.post("/admin/crm/flows", json={"name": "WA"})).json()["flow_id"]
        saved = (await c.put(f"/admin/crm/flows/{flow_id}/draft", json={"graph": g, "base_revision": 1})).json()
    assert any(i["code"] == "unknown_whatsapp" for i in saved["issues"])


def test_catalog_defaults_without_sales_registration():
    rep_tasks = flows.catalog()["rep_tasks"]
    assert {t["key"] for t in rep_tasks} >= {"pricing_return", "high_intent"}


async def test_create_edit_publish_pause(monkeypatch):
    async with _client(_app(monkeypatch)) as c:
        flow_id = (await c.post("/admin/crm/flows", json={"name": "Welcome"})).json()["flow_id"]
        got = (await c.get(f"/admin/crm/flows/{flow_id}")).json()
        assert got["draft_revision"] == 1 and got["status"] == "draft" and got["runs_active"] == 1

        bad = sample()
        bad["nodes"][1]["props"]["template_key"] = "mkt_draft"
        saved = await c.put(f"/admin/crm/flows/{flow_id}/draft", json={"graph": bad, "base_revision": 1})
        assert saved.status_code == 200 and any(i["code"] == "unpublished_email" for i in saved.json()["issues"])
        refused = await c.post(f"/admin/crm/flows/{flow_id}/publish", json={"base_revision": 2})
        assert refused.status_code == 422 and refused.json()["detail"]["errors"]

        stale = await c.put(f"/admin/crm/flows/{flow_id}/draft", json={"graph": sample(), "base_revision": 1})
        assert stale.status_code == 409 and stale.json()["detail"]["current_revision"] == 2
        assert (await c.put(f"/admin/crm/flows/{flow_id}/draft", json={"graph": sample(), "base_revision": 2})).json()["draft_revision"] == 3
        published = await c.post(f"/admin/crm/flows/{flow_id}/publish", json={"base_revision": 3})
        assert published.json() == {"published_version": 1}

        assert (await c.post(f"/admin/crm/flows/{flow_id}/status", json={"status": "paused"})).json() == {"status": "paused"}
        assert (await c.get("/admin/crm/flows")).json()[0]["status"] == "paused"
        assert (await c.get(f"/admin/crm/flows/{flow_id}/versions")).json()[0]["version"] == 1
        restored = await c.post(f"/admin/crm/flows/{flow_id}/restore/1", json={"base_revision": 3})
        assert restored.json()["draft_revision"] == 4


async def test_resume_needs_a_published_version_and_builtin_clone(monkeypatch):
    async with _client(_app(monkeypatch)) as c:
        flow_id = (await c.post("/admin/crm/flows", json={"name": "Copy", "from_builtin": "warm"})).json()["flow_id"]
        assert FakeRepo.rows[flow_id]["source_builtin"] == "warm"
        assert flows.trigger_props(FakeRepo.rows[flow_id]["draft"])["require_tags"] == ["time:3months"]
        assert (await c.post(f"/admin/crm/flows/{flow_id}/status", json={"status": "published"})).status_code == 409
        assert (await c.post("/admin/crm/flows", json={"name": "x", "from_builtin": "nope"})).status_code == 404
        assert len((await c.get("/admin/crm/flows/builtin")).json()) >= 10


async def test_simulate_endpoint(monkeypatch):
    async with _client(_app(monkeypatch)) as c:
        flow_id = (await c.post("/admin/crm/flows", json={"name": "Sim"})).json()["flow_id"]
        body = (await c.post(f"/admin/crm/flows/{flow_id}/simulate", json={"graph": sample(), "tags": ["pain:followup"]})).json()
    assert body["ended"] == "exit" and [s["node"] for s in body["steps"]][-1] == "x"


async def test_unknown_flow_and_bad_ids(monkeypatch):
    async with _client(_app(monkeypatch)) as c:
        assert (await c.get("/admin/crm/flows/abcdef123456")).status_code == 404
        assert (await c.get("/admin/crm/flows/NOT-AN-ID")).status_code == 422


def test_workflow_id_fits_the_runs_table():
    assert len(flows.run_automation("a" * 12)) <= 40
    assert len(flows.flow_workflow_id("a" * 12, "f" * 64, "202612")) <= 200


# ------------------------------------------------------------------ gate and step actions (b2b)


class GateRepo:
    contact: dict = {}
    intent: int = 0

    def __init__(self, session=None):
        pass

    async def get_marketing_contact(self, key):
        return GateRepo.contact

    async def intent_score(self, key, since):
        return GateRepo.intent


class GateFlows:
    state = "published"

    def __init__(self, session=None):
        pass

    async def status(self, flow_id):
        return GateFlows.state


class _Session:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


def _gate_env(monkeypatch, *, contact, state="published", intent_score=0, **overrides):
    from app.modules.marketing.infrastructure import flow_repository

    GateRepo.contact, GateRepo.intent, GateFlows.state = contact, intent_score, state
    monkeypatch.setattr(acts, "MarketingRepository", GateRepo)
    monkeypatch.setattr(flow_repository, "FlowRepository", GateFlows)
    monkeypatch.setattr(acts, "marketing_session", _Session)
    monkeypatch.setattr(acts, "_settings", lambda: _settings(crm_marketing_automations="all", **overrides))


def _gate_cmd(**extra):
    return {
        "flow_id": "abcdef123456", "email": "a@b.co", "email_key": intent.email_key("a@b.co"), "lead_id": None,
        "trigger": {"exit_tags": ["flag:duplicate"], "exit_intent": 60}, "capped": False, **extra,
    }


async def test_gate_returns_tags_and_the_crm_target(monkeypatch):
    contact = {"tags": ["pain:x"], "lead_id": "L1", "fields": {"crm_lead_id": "12", "crm_deal_id": "34"}}
    _gate_env(monkeypatch, contact=contact, intent_score=20)
    gate = await acts.crm_flow_gate(_gate_cmd())
    assert gate == {"tags": ["pain:x"], "intent": 20, "is_lead": True, "target": {"entity": "deal", "bitrix_id": 34}}
    _gate_env(monkeypatch, contact={"tags": [], "fields": {}})
    assert (await acts.crm_flow_gate(_gate_cmd()))["target"] is None
    assert (await acts.crm_flow_gate(_gate_cmd()))["is_lead"] is False


async def test_gate_stops(monkeypatch):
    _gate_env(monkeypatch, contact={"tags": []}, state="paused")
    assert await acts.crm_flow_gate(_gate_cmd()) == {"stop": "flow_paused"}
    _gate_env(monkeypatch, contact={"tags": []}, state=None)
    assert await acts.crm_flow_gate(_gate_cmd()) == {"stop": "flow_deleted"}
    _gate_env(monkeypatch, contact={"tags": ["SA-Unsubscribed"]})
    assert await acts.crm_flow_gate(_gate_cmd()) == {"stop": "unsubscribed"}
    _gate_env(monkeypatch, contact={"tags": ["flag:duplicate"]})
    assert await acts.crm_flow_gate(_gate_cmd()) == {"stop": "tag:flag:duplicate"}
    _gate_env(monkeypatch, contact={"tags": []}, intent_score=70)
    assert await acts.crm_flow_gate(_gate_cmd()) == {"stop": "goal:intent"}
    _gate_env(monkeypatch, contact={"tags": []}, crm_flows_enabled=False)
    assert await acts.crm_flow_gate(_gate_cmd()) == {"stop": "flows_disabled"}


async def test_whatsapp_step_asks_sales_to_send_and_skips_stay_skipped(monkeypatch):
    from app.platform import events as platform_events

    published = []

    async def publish_now(event):
        published.append(event)
        return 1

    monkeypatch.setattr(platform_events, "publish_now", publish_now)
    settings = _settings()
    cmd = {"action": "whatsapp", "params": {"template": "sa_no_answer"}, "entity": "lead", "bitrix_id": 7,
           "workflow_id": "crm-flow-abc-key", "step_key": "flow:s1", "lead_id": "L-1"}
    assert await acts._perform(cmd, settings) == "whatsapp_queued"
    (event,) = published
    assert event.name == "marketing.whatsapp_requested"
    assert event.key == "flow-wa:crm-flow-abc-key:flow:s1"
    assert event.payload == {"workflow_id": "crm-flow-abc-key", "step_key": "flow:s1", "template": "sa_no_answer",
                             "entity": "lead", "bitrix_id": 7, "lead_id": "L-1"}
    with pytest.raises(acts._Skip, match="no_bitrix_record"):
        await acts._perform({**cmd, "bitrix_id": None}, settings)
    with pytest.raises(acts._Skip, match="no_bitrix_record"):
        await acts._perform({"action": "flow_skip", "params": {"reason": "no_bitrix_record"}}, settings)


async def test_comment_goes_through_the_crm_port(monkeypatch):
    notes = []

    class FakeCrm:
        async def add_note(self, ref, text):
            notes.append((str(ref), text))
            return "note-1"

    monkeypatch.setattr(acts, "_crm", lambda settings: FakeCrm())
    ref = await acts._perform({"action": "comment", "params": {"text": "hello"}, "entity": "deal", "bitrix_id": 34}, _settings())
    assert ref == "note-1" and notes == [("deal:34", "hello")]
    monkeypatch.setattr(acts, "_crm", lambda settings: None)
    with pytest.raises(acts._Skip, match="crm_not_configured"):
        await acts._perform({"action": "comment", "params": {"text": "hello"}, "entity": "deal", "bitrix_id": 34}, _settings())


async def test_tag_step_records_on_the_marketing_contact(monkeypatch):
    recorded = []

    class FakeAutomations:
        def __init__(self, repo, settings):
            pass

        async def record(self, *, email, tags):
            recorded.append((email, tags))
            return []

    monkeypatch.setattr(acts, "MarketingAutomations", FakeAutomations)
    monkeypatch.setattr(acts, "marketing_session", _Session)
    monkeypatch.setattr(acts.b2b_email, "recipient_allowed", lambda settings, email: True)
    ref = await acts._perform({"action": "marketing_tag", "params": {"email": "a@b.co", "tags": ["interest:x"]}}, _settings())
    assert ref == "interest:x" and recorded == [("a@b.co", ["interest:x"])]


class HookRepo:
    def __init__(self, before):
        self.before = list(before)

    async def get_marketing_contact(self, key):
        return {"email_key": key, "tags": self.before, "lead_id": "L1"}

    async def upsert_marketing_contact(self, *, email_key, email, tags, **kw):
        return list(dict.fromkeys([*self.before, *tags]))


async def test_record_dispatches_new_tags_and_the_event(monkeypatch):
    from app.modules.marketing.application.automations import MarketingAutomations

    seen = []

    class Dispatcher:
        _flows = FakeFlows([])

        async def live(self):
            return LIVE

        async def occurred(self, *, email, occurrences, tags, lead_id):
            seen.append((list(occurrences), lead_id))
            return []

    service = MarketingAutomations(HookRepo(["pain:x"]), _settings(crm_marketing_automations=""))
    monkeypatch.setattr(service, "_dispatcher", lambda: Dispatcher())
    await service.record(email="a@b.co", tags=["pain:x", "sector:y"], event="lead_created")
    assert seen == [([("event", "lead_created"), ("tag_added", "sector:y")], "L1")]
