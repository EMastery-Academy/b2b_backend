"""Stage automations: flows that start when a lead/deal enters a CRM stage, the move / update steps,
the stage-changed event from sales, the WhatsApp hand-off to sales and custom WhatsApp templates."""

from types import SimpleNamespace

import pytest

from app.modules.integrations.domain.models import CrmRecord, EntityKind, EntityRef, Stage, StageGroup
from app.modules.marketing.application.flow_builder import FlowBuildError, Trigger, build_graph
from app.modules.marketing.domain import flows
from app.modules.marketing.workflows import activities as acts

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _graph(trigger: dict, *steps: dict) -> dict:
    nodes = [{"id": "trigger", "type": "trigger", "props": trigger}]
    edges, previous = [], "trigger"
    for index, step in enumerate(steps, start=1):
        nodes.append({"id": f"s{index}", "type": step["type"], "props": {k: v for k, v in step.items() if k != "type"}})
        edges.append({"id": f"e{index}", "source": previous, "target": f"s{index}", "handle": "next"})
        previous = f"s{index}"
    nodes.append({"id": "end", "type": "exit", "props": {}})
    edges.append({"id": "e-end", "source": previous, "target": "end", "handle": "next"})
    return {"schema_version": flows.SCHEMA_VERSION, "nodes": nodes, "edges": edges}


# --------------------------------------------------------------------------- domain


def test_stage_trigger_and_crm_steps_validate() -> None:
    graph = _graph({"on": "stage", "value": "lead:UC_G24FQL"},
                   {"type": "whatsapp", "template": "sa_no_answer"},
                   {"type": "wait", "amount": 1, "unit": "days"},
                   {"type": "crm_move", "stage": "deal:C3:UC_ABC123"},
                   {"type": "crm_update", "fields": {"comments": "auto", "amount": 900}})
    assert flows.errors(flows.validate(graph, stages=["lead:UC_G24FQL", "deal:C3:UC_ABC123"])) == []
    codes = {i["code"] for i in flows.validate(graph, stages=["lead:NEW"])}
    assert "unknown_stage" in codes


@pytest.mark.parametrize("step, code", [
    ({"type": "crm_move", "stage": "UC_X"}, "bad_stage"),
    ({"type": "crm_move", "stage": "contact:1"}, "bad_stage"),
    ({"type": "crm_update", "fields": {}}, "bad_fields"),
    ({"type": "crm_update", "fields": {"status": "JUNK"}}, "bad_field"),
    ({"type": "crm_update", "fields": {"comments": True}}, "bad_field"),
])
def test_bad_crm_steps_are_errors(step, code) -> None:
    graph = _graph({"on": "stage", "value": "lead:NEW"}, step)
    assert code in {i["code"] for i in flows.errors(flows.validate(graph))}


def test_stage_occurrence_starts_only_its_own_stage() -> None:
    trigger = {"on": "stage", "value": "lead:UC_X", "exclude_tags": ["flag:duplicate"]}
    assert flows.matches(trigger, "stage", "lead:UC_X", [], is_lead=True)
    assert not flows.matches(trigger, "stage", "lead:UC_Y", [], is_lead=True)
    assert not flows.matches(trigger, "stage", "lead:UC_X", ["flag:duplicate"], is_lead=True)
    assert flows.event_matches({"on": "stage", "value": "deal:WON"}, "stage", "deal:WON")
    assert "stage" in flows.catalog()["trigger_on"] and "stage" in flows.catalog()["wait_on"]
    assert {"crm_move", "crm_update"} <= {t["type"] for t in flows.catalog()["node_types"]}


def test_builder_makes_a_stage_flow() -> None:
    graph = build_graph(Trigger("stage", "lead:UC_X"), [{"type": "whatsapp", "template": "sa_no_answer"},
                                                        {"type": "crm_move", "stage": "lead:UC_Y"}])
    assert flows.trigger_props(graph)["on"] == "stage"
    assert [n["type"] for n in graph["nodes"]] == ["trigger", "whatsapp", "crm_move", "exit"]
    simulation = flows.simulate(graph, tags=Trigger("stage", "lead:UC_X").sample_tags())
    assert simulation["ended"] == "exit"
    with pytest.raises(FlowBuildError):
        Trigger("stage", "UC_X").props()


# --------------------------------------------------------------------------- activities


class FakeCrm:
    def __init__(self, record: CrmRecord, stages: list[str]) -> None:
        self.record = record
        self.stages = stages
        self.updates: list = []
        self.field_updates: list = []

    async def get(self, ref):
        return self.record if ref.id == self.record.ref.id else None

    async def list_stages(self, kind, pipeline=None):
        return [Stage(id=s, name=s, sort=i, group=StageGroup.OPEN) for i, s in enumerate(self.stages)]

    async def update(self, ref, changes):
        self.updates.append((ref, changes.status))

    # CrmAdmin surface used by the crm_update step
    async def field_schema(self, kind): return []
    async def update_fields(self, ref, fields):
        self.field_updates.append((ref, dict(fields)))
        return sorted(fields)
    async def create_contact(self, fields): return "1"
    async def create_deal(self, fields): return "1"
    async def move_deal_pipeline(self, deal_id, pipeline, stage_id): return None
    async def create_stage(self, kind, **kw): return None
    async def update_stage(self, kind, stage_id, **kw): return None
    async def delete_stage(self, kind, stage_id, **kw): return None
    async def stage_has_records(self, kind, stage_id, **kw): return False
    async def create_pipeline(self, name, **kw): return None
    async def rename_pipeline(self, pipeline_id, name): return None
    async def granted_scopes(self): return None


async def test_move_step_moves_the_record_and_checks_the_stage(monkeypatch) -> None:
    crm = FakeCrm(CrmRecord(ref=EntityRef(EntityKind.LEAD, "7"), status="NEW"), ["NEW", "UC_Y"])
    monkeypatch.setattr(acts, "_crm", lambda settings: crm)
    cmd = {"action": "crm_move", "entity": "lead", "bitrix_id": 7, "params": {"stage": "lead:UC_Y"}}
    assert await acts._perform(cmd, SimpleNamespace()) == "lead:7 NEW->UC_Y"
    assert crm.updates == [(EntityRef(EntityKind.LEAD, "7"), "UC_Y")]
    with pytest.raises(acts._Skip, match="stage_not_in_pipeline"):
        await acts._perform({**cmd, "params": {"stage": "lead:UC_Z"}}, SimpleNamespace())


async def test_update_step_sets_only_allowed_fields(monkeypatch) -> None:
    crm = FakeCrm(CrmRecord(ref=EntityRef(EntityKind.DEAL, "9")), [])
    monkeypatch.setattr(acts, "_crm", lambda settings: crm)
    cmd = {"action": "crm_update", "entity": "deal", "bitrix_id": 9,
           "params": {"fields": {"comments": "auto", "STATUS_ID": "WON"}}}
    assert await acts._perform(cmd, SimpleNamespace()) == "comments"
    assert crm.field_updates == [(EntityRef(EntityKind.DEAL, "9"), {"comments": "auto"})]


# --------------------------------------------------------------------------- sales -> marketing


async def test_a_status_change_publishes_stage_changed(monkeypatch) -> None:
    from app.modules.sales.application import lead_sync
    from app.platform import events as platform_events

    published = []

    async def publish_now(event):
        published.append(event)
        return 1

    monkeypatch.setattr(platform_events, "publish_now", publish_now)

    class Repo:
        async def stage_map(self, entity): return {}
        async def update_lead(self, lead_id, **changes): pass

    row = {"lead_id": "L1", "bitrix_lead_id": 7, "status": "running", "stage": "new", "full_name": "Ali",
           "email": "ali@acme.test", "phone": None, "company": "Acme", "assigned_user_id": None,
           "bitrix_status_id": "NEW", "bitrix_deal_id": None}
    record = CrmRecord(ref=EntityRef(EntityKind.LEAD, "7"), status="UC_G24FQL", first_name="Ali", company="Acme",
                       emails=("ali@acme.test",))
    await lead_sync.sync_lead_row(Repo(), row, record)
    (event,) = [e for e in published if e.name == "sales.stage_changed"]
    assert event.payload["stage"] == "lead:UC_G24FQL" and event.payload["previous"] == "lead:NEW"
    assert event.payload["crm_lead_id"] == 7 and event.key.startswith("stage:lead:7:NEW>UC_G24FQL:")


async def test_flow_whatsapp_event_is_sent_by_sales_once(monkeypatch) -> None:
    from app.modules.sales.application import subscribers
    from app.modules.sales.workflows import activities as sales_acts
    from app.platform.events import IntegrationEvent

    calls = []

    async def crm_step(cmd):
        calls.append(cmd)
        return {"status": "succeeded", "ref": "sendpulse:1"}

    monkeypatch.setattr(sales_acts, "crm_step", crm_step)
    monkeypatch.setattr(subscribers, "get_settings", lambda: SimpleNamespace(crm_enabled=True))
    event = IntegrationEvent("marketing.whatsapp_requested", "flow-wa:w:flow:s1",
                             {"workflow_id": "crm-flow-abc-k", "step_key": "flow:s1", "template": "sa_no_answer",
                              "entity": "lead", "bitrix_id": 7, "lead_id": "L1"})
    await subscribers.on_whatsapp_requested(event)
    assert calls == [{"workflow_id": "crm-flow-abc-k", "step_key": "flow:s1:whatsapp", "action": "whatsapp",
                      "entity": "lead", "bitrix_id": 7, "lead_id": "L1", "params": {"template": "sa_no_answer"}}]


def test_events_are_subscribed() -> None:
    from app.platform.events import subscribers_for

    assert subscribers_for("sales.stage_changed") == ("app.modules.marketing.application.mirror:on_stage_changed",)
    assert subscribers_for("marketing.whatsapp_requested") == (
        "app.modules.sales.application.subscribers:on_whatsapp_requested",)


# --------------------------------------------------------------------------- custom WhatsApp templates


def test_custom_templates_are_checked_and_resolved() -> None:
    import json

    from app.modules.sales.domain.whatsapp_catalog import check_custom, draft_payload, parse_custom, resolve

    good = {"category": "MARKETING", "body": "هلا {{1}}، هذا رابط الجلسة: {{2}}\nحيّاكم الله.",
            "params": ["first_name", "meeting_link"]}
    assert check_custom("sa_budget_followup", good) == []
    assert "built-in" in " ".join(check_custom("sa_no_answer", good))
    assert check_custom("x", good)  # key too short
    assert any("starts or ends" in p for p in check_custom("ok_key", {**good, "body": "{{1}} هلا {{2}}"}))
    assert any("placeholders" in p for p in check_custom("ok_key", {**good, "params": ["first_name"]}))
    assert any("param" in p for p in check_custom("ok_key", {**good, "params": ["first_name", "password"]}))

    assert any("booking page" in p for p in check_custom("ok_key", {
        **good, "body": "هلا {{1}}، احجزوا: https://emastryacademy.bitrix24.site/a/ {{2}} حيّاكم"}))

    custom = parse_custom(json.dumps({"sa_budget_followup": good, "broken": {"category": "X"}}, ensure_ascii=False))
    assert list(custom) == ["sa_budget_followup"]
    entry = resolve("sa_budget_followup", {}, custom)
    assert entry is not None and entry.name == "sa_budget_followup" and entry.category == "MARKETING"
    payload = draft_payload(entry)
    assert payload["components"][0]["example"]["body_text"] == [["أحمد", "https://meet.google.com/abc-defg-hij"]]
    assert resolve("sa_budget_followup", {}) is None
