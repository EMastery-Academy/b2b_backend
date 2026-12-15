"""CRM admin through the MCP: stages, pipelines, record edits, lead conversion, pipeline moves, the
permission check and contact edits from Bitrix. Runs against the in-memory Bitrix simulator."""

from types import SimpleNamespace

import pytest

from app.core.errors import ValidationError
from app.modules.integrations.application.ports import CrmAdmin
from app.modules.integrations.domain.conventions import ORIGINATOR_ID
from app.modules.integrations.domain.models import EntityKind, EntityRef, StageGroup
from app.modules.integrations.infrastructure.bitrix.provider import BitrixCrmProvider
from app.modules.integrations.infrastructure.bitrix.simulator import MemorySimStore, SimulatedBitrixAdapter
from app.modules.sales.application.admin_crm import OutOfScopeError, SalesAcademyCrm

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Repo:
    def __init__(self) -> None:
        self.leads: dict[str, dict] = {}
        self.pruned: list[tuple] = []
        self.stages: dict[tuple, dict] = {}

    async def get_lead_by_bitrix(self, bitrix_id):
        return next((dict(r) for r in self.leads.values() if r.get("bitrix_lead_id") == int(bitrix_id)), None)

    async def get_lead_by_deal(self, deal_id):
        return next((dict(r) for r in self.leads.values() if r.get("bitrix_deal_id") == int(deal_id)), None)

    async def get_execution(self, workflow_id):
        return None

    async def update_lead(self, lead_id, **changes):
        self.leads[str(lead_id)].update(changes)

    async def stage_map(self, entity):
        return {}

    async def prune_stages(self, *, entity_type, category_id, keep):
        self.pruned.append((entity_type, category_id, tuple(keep)))
        return 0

    async def upsert_stage(self, **values):
        self.stages[(values["entity_type"], values["category_id"], values["bitrix_stage_id"])] = values

    async def inbound_event_counts(self, *, days=7):
        return {"ONCRMLEADUPDATE": 12, "ONCRMLEADADD": 3}


def _settings(**overrides):
    values = {"crm_deal_category_id": None, "crm_no_answer_enabled": True,
              "crm_lead_no_answer_status_ids": "UC_G24FQL|UC_NOANS1,UC_NOANS2,UC_NOANS3", "crm_manager_user_id": None}
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def world():
    adapter = SimulatedBitrixAdapter(MemorySimStore())
    provider = BitrixCrmProvider(adapter)
    repo = Repo()
    return SimpleNamespace(adapter=adapter, provider=provider, repo=repo,
                           crm=SalesAcademyCrm(repo, provider, _settings()))


async def _lead(world, **fields) -> int:
    base = {"TITLE": "Acme", "NAME": "Ali", "COMPANY_TITLE": "Acme Co", "ORIGINATOR_ID": ORIGINATOR_ID,
            "EMAIL": [{"VALUE": "ali@acme.test", "VALUE_TYPE": "WORK"}], "PHONE": [{"VALUE": "+966500000001"}]}
    lead_id = await world.adapter.add_lead({**base, **fields})
    world.repo.leads["L1"] = {"lead_id": "L1", "bitrix_lead_id": lead_id, "status": "running", "stage": "new",
                              "full_name": "Ali", "email": "ali@acme.test", "phone": "+966500000001",
                              "company": "Acme Co", "assigned_user_id": None, "bitrix_deal_id": None,
                              "bitrix_status_id": "NEW"}
    return lead_id


# --------------------------------------------------------------------------- stages and pipelines


async def test_the_bitrix_provider_offers_crm_admin(world) -> None:
    assert isinstance(world.provider, CrmAdmin)


async def test_create_rename_and_delete_a_lead_stage(world) -> None:
    created = (await world.crm.create_stage("lead", name="Follow up later", color="#FFAA00"))["created"]
    assert created["id"].startswith("UC_") and len(created["id"]) == 9
    ids = [s.id for s in await world.provider.list_stages(EntityKind.LEAD)]
    assert created["id"] in ids
    lead_prunes = [keep for entity, _, keep in world.repo.pruned if entity == "lead"]
    assert created["id"] in lead_prunes[-1]  # the stage map was re-synced
    with pytest.raises(ValidationError, match="already exists"):
        await world.crm.create_stage("lead", name="follow  UP later")

    await world.crm.update_stage("lead", created["id"], name="Call back later", sort=26)
    stage = next(s for s in await world.provider.list_stages(EntityKind.LEAD) if s.id == created["id"])
    assert (stage.name, stage.sort) == ("Call back later", 26)

    await world.crm.delete_stage("lead", created["id"])
    assert created["id"] not in [s.id for s in await world.provider.list_stages(EntityKind.LEAD)]


async def test_a_new_open_stage_goes_after_the_last_open_one(world) -> None:
    stages = await world.provider.list_stages(EntityKind.LEAD)
    last_open = max(s.sort for s in stages if s.group == StageGroup.OPEN)
    created = (await world.crm.create_stage("lead", name="Waiting for budget"))["created"]
    assert created["sort"] == last_open + 5


async def test_delete_refuses_system_ladder_and_busy_stages(world) -> None:
    with pytest.raises(ValidationError, match="system stage"):
        await world.crm.delete_stage("lead", "CONVERTED")
    with pytest.raises(ValidationError, match="No Answer ladder"):
        await world.crm.delete_stage("lead", "UC_NOANS1")
    await _lead(world, STATUS_ID="UC_OBU0PZ")
    with pytest.raises(ValidationError, match="still holds"):
        await world.crm.delete_stage("lead", "UC_OBU0PZ")


async def test_won_stages_cannot_be_added(world) -> None:
    with pytest.raises(ValidationError, match="open or lost"):
        await world.crm.create_stage("lead", name="Won again", group="won")


async def test_new_pipeline_gets_default_stages_and_prefixed_custom_ones(world) -> None:
    result = await world.crm.create_pipeline("Customer Success")
    pipeline = result["created"]["id"]
    assert [s["id"] for s in result["stages"]][:2] == [f"C{pipeline}:NEW", f"C{pipeline}:PREPARATION"]
    created = (await world.crm.create_stage("deal", name="Kick-off call", pipeline=pipeline))["created"]
    assert created["id"].startswith(f"C{pipeline}:UC_") and created["pipeline"] == pipeline
    await world.crm.rename_pipeline(pipeline, "Customer Success (KSA)")
    assert any(p.name == "Customer Success (KSA)" for p in await world.provider.list_pipelines())
    with pytest.raises(ValidationError, match="already exists"):
        await world.crm.create_pipeline("customer success (ksa)")


# --------------------------------------------------------------------------- record edits


async def test_update_lead_fields_replaces_emails_and_follows_locally(world) -> None:
    lead_id = await _lead(world)
    result = await world.crm.update_fields("lead", lead_id, {
        "first_name": "Aly", "company": "Acme Holding", "emails": ["aly@acme.test"], "comments": "VIP"})
    assert result["changed"] == ["COMMENTS", "COMPANY_TITLE", "EMAIL", "NAME"]
    raw = await world.adapter.get_lead(lead_id)
    assert [e["VALUE"] for e in raw["EMAIL"]] == ["aly@acme.test"]
    assert raw["NAME"] == "Aly" and raw["COMPANY_TITLE"] == "Acme Holding"
    assert world.repo.leads["L1"]["email"] == "aly@acme.test" and world.repo.leads["L1"]["company"] == "Acme Holding"


async def test_update_refuses_status_unknown_and_read_only_fields(world) -> None:
    lead_id = await _lead(world)
    for fields, message in (({"status": "JUNK"}, "cannot be set"), ({"STATUS_ID": "JUNK"}, "cannot be set"),
                            ({"UF_CRM_NOPE": "x"}, "not a writable"), ({"amount": 5, "contact_id": 3}, "cannot be set")):
        with pytest.raises(ValidationError, match=message):
            await world.crm.update_fields("lead", lead_id, fields)
    await world.crm.update_fields("lead", lead_id, {"UF_CRM_SA_TAGS": ["x"]})  # writable custom code


async def test_other_campaigns_leads_are_out_of_scope(world) -> None:
    other = await world.adapter.add_lead({"TITLE": "Other team", "ORIGINATOR_ID": "someone-else"})
    with pytest.raises(OutOfScopeError):
        await world.crm.update_fields("lead", other, {"comments": "x"})
    with pytest.raises(OutOfScopeError):
        await world.crm.convert_lead(other, pipeline="0")


# --------------------------------------------------------------------------- conversion and pipeline moves


async def test_convert_lead_into_a_deal_once(world) -> None:
    lead_id = await _lead(world)
    result = await world.crm.convert_lead(lead_id, pipeline="0", stage_id="UC_MTGHELD", amount=1200, currency="SAR")
    assert result["created"] and result["stage_id"] == "UC_MTGHELD"
    deal = await world.adapter.get_deal(int(result["deal_id"]))
    assert deal["LEAD_ID"] == lead_id and deal["CATEGORY_ID"] == "0" and deal["OPPORTUNITY"] == 1200
    contact = await world.adapter.get_contact(int(result["contact_id"]))
    assert [e["VALUE"] for e in contact["EMAIL"]] == ["ali@acme.test"]
    assert (await world.adapter.get_lead(lead_id))["STATUS_ID"] == "CONVERTED"
    assert world.repo.leads["L1"]["bitrix_deal_id"] == int(result["deal_id"])
    again = await world.crm.convert_lead(lead_id, pipeline="0")
    assert again["created"] is False and again["deal_id"] == result["deal_id"]


async def test_convert_checks_the_pipeline_and_stage(world) -> None:
    lead_id = await _lead(world)
    with pytest.raises(ValidationError, match="does not exist"):
        await world.crm.convert_lead(lead_id, pipeline="77")
    with pytest.raises(ValidationError, match="is not a stage of pipeline"):
        await world.crm.convert_lead(lead_id, pipeline="0", stage_id="NOPE")


async def test_move_a_deal_to_another_pipeline(world) -> None:
    lead_id = await _lead(world)
    deal_id = (await world.crm.convert_lead(lead_id, pipeline="0"))["deal_id"]
    pipeline = (await world.crm.create_pipeline("Onboarding"))["created"]["id"]
    with pytest.raises(ValidationError, match="is not a stage of pipeline"):
        await world.crm.move_deal_pipeline(deal_id, pipeline=pipeline, stage_id="UC_MTGHELD")
    result = await world.crm.move_deal_pipeline(deal_id, pipeline=pipeline)
    assert result["changed"] and result["stage_id"] == f"C{pipeline}:NEW"
    assert result["leaves_sales_academy_scope"] is False  # no pipeline pinned
    deal = await world.adapter.get_deal(int(deal_id))
    assert (deal["CATEGORY_ID"], deal["STAGE_ID"]) == (pipeline, f"C{pipeline}:NEW")
    assert (await world.crm.move_deal_pipeline(deal_id, pipeline=pipeline))["changed"] is False


# --------------------------------------------------------------------------- permissions


async def test_permissions_report_missing_scopes_and_received_events(world) -> None:
    async def scopes():
        return {"webhook": ["crm", "user_basic"], "fallback": "insufficient_scope"}

    world.adapter.scopes = scopes
    report = await world.crm.permissions()
    endpoints = report["inbound_webhook"]["endpoints"]
    assert endpoints["webhook"]["missing"] == ["bizproc", "task"]
    assert endpoints["fallback"]["error"] == "insufficient_scope"
    events = {row["event"]: row["received_7d"] for row in report["outbound_webhook"]["events"]}
    assert events["ONCRMLEADUPDATE"] == 12 and events["ONCRMCONTACTUPDATE"] == 0
    assert report["probe"]["admin"] is True


# --------------------------------------------------------------------------- contact edits from Bitrix


async def test_contact_update_webhook_reaches_the_lead_row(world) -> None:
    from app.modules.sales.application.lead_sync import sync_contact

    lead_id = await _lead(world)
    contact_id = (await world.crm.convert_lead(lead_id, pipeline="0"))["contact_id"]
    await world.adapter.update_contact(int(contact_id), {"PHONE": [{"ID": "1", "VALUE": "+966511111111"}],
                                                         "LEAD_ID": str(lead_id)})
    changes = await sync_contact(world.repo, world.provider, contact_id)
    assert changes == {"phone": "+966511111111"}
    assert world.repo.leads["L1"]["phone"] == "+966511111111"


async def test_contact_update_event_is_parsed() -> None:
    provider = BitrixCrmProvider(SimulatedBitrixAdapter(MemorySimStore()), outbound_token="t")
    payload = {"event": "ONCRMCONTACTUPDATE", "data[FIELDS][ID]": "42", "auth[application_token]": "t", "ts": "1"}
    (event,) = provider.parse_webhook(payload)
    assert event.ref == EntityRef(EntityKind.CONTACT, "42") and event.action == "updated"


@pytest.mark.parametrize("method, path, endpoint", [
    ("GET", "/admin/crm/bitrix/fields/lead", "fields"),
    ("GET", "/admin/crm/bitrix/permissions", "permissions"),
    ("PATCH", "/admin/crm/bitrix/pipelines/3", "rename_pipeline"),
    ("PATCH", "/admin/crm/bitrix/stages/lead/UC_X", "update_stage"),
    ("DELETE", "/admin/crm/bitrix/stages/deal/C3:UC_X", "delete_stage"),
    ("PATCH", "/admin/crm/bitrix/lead/12", "update_record"),
    ("PATCH", "/admin/crm/bitrix/contacts/5", "update_contact"),
    ("POST", "/admin/crm/bitrix/lead/12/convert", "convert_lead"),
    ("POST", "/admin/crm/bitrix/deal/12/pipeline", "move_deal_pipeline"),
    ("POST", "/admin/crm/bitrix/lead/12/move", "move"),
    ("GET", "/admin/crm/bitrix/lead/12", "record"),
])
def test_admin_routes_reach_their_endpoint(method, path, endpoint) -> None:
    from starlette.routing import Match

    from app.modules.sales.presentation.bitrix_router import router

    scope = {"type": "http", "method": method, "path": path, "root_path": "", "query_string": b"", "headers": []}
    full = next(route for route in router.routes if route.matches(scope)[0] == Match.FULL)
    assert full.endpoint.__name__ == endpoint
