"""CrmRouter: which Bitrix changes start or wake a journey."""

from types import SimpleNamespace

import pytest

from tests.unit.sales.crm_fakes import bitrix
from app.modules.sales.application.services import CrmRouter

pytestmark = pytest.mark.anyio


class FakeRepo:
    def __init__(self, *, by_bitrix=None, recent=None):
        self.by_bitrix = by_bitrix or {}
        self.recent = recent
        self.adopted = []

    async def get_lead_by_bitrix(self, bitrix_id):
        return self.by_bitrix.get(bitrix_id)

    async def get_lead(self, lead_id):
        return None

    async def find_recent_lead(self, *, email, phone, hours=24):
        return self.recent

    async def adopt_bitrix_lead(self, bitrix_id, values):
        self.adopted.append((bitrix_id, values))
        return {"lead_id": "adopted-1"}, True


class FakeCrm:
    def __init__(self, record):
        self.record = record
        self.comments = []

    async def get_lead(self, bitrix_id):
        return self.record

    async def add_comment(self, *, entity_type, entity_id, text):
        self.comments.append((entity_id, text))
        return 1


class FakeStarter:
    def __init__(self):
        self.signalled = []

    async def signal_lead_journey(self, lead_id):
        self.signalled.append(lead_id)


SETTINGS = SimpleNamespace(crm_deal_category_id=None, crm_adopt_bitrix_leads=True)
FALLBACK = {
    "SOURCE_DESCRIPTION": "B2B Sales Academy — booking form (fallback)",
    "EMAIL": [{"VALUE": "sara@elite.sa"}],
    "PHONE": [{"VALUE": "+966500000001"}],
    "TITLE": "Elite",
}


async def test_known_lead_is_signalled() -> None:
    starter = FakeStarter()
    router = CrmRouter(FakeRepo(by_bitrix={5: {"lead_id": "L5"}}), bitrix(FakeCrm(None)), starter, SETTINGS)
    assert await router.route("lead", 5, "ONCRMLEADUPDATE") == "signalled"
    assert starter.signalled == ["L5"]


async def test_fallback_lead_is_adopted() -> None:
    repo, starter = FakeRepo(), FakeStarter()
    assert await CrmRouter(repo, bitrix(FakeCrm(FALLBACK)), starter, SETTINGS).route("lead", 9, "ONCRMLEADADD") == "signalled"
    assert repo.adopted[0][1]["source"] == "fallback"
    assert starter.signalled == ["adopted-1"]


async def test_fallback_twin_of_a_stored_lead_is_not_adopted() -> None:
    repo, crm, starter = FakeRepo(recent={"lead_id": "L1", "bitrix_lead_id": 3382}), FakeCrm(FALLBACK), FakeStarter()
    assert await CrmRouter(repo, bitrix(crm), starter, SETTINGS).route("lead", 3383, "ONCRMLEADADD") == "ignored"
    assert repo.adopted == [] and starter.signalled == []
    assert crm.comments and "3382" in crm.comments[0][1]


async def test_other_portal_leads_are_ignored() -> None:
    repo, starter = FakeRepo(), FakeStarter()
    record = {"SOURCE_DESCRIPTION": "Website chat", "EMAIL": []}
    assert await CrmRouter(repo, bitrix(FakeCrm(record)), starter, SETTINGS).route("lead", 11, "ONCRMLEADADD") == "ignored"
    assert repo.adopted == []


async def test_adoption_can_be_switched_off() -> None:
    repo, starter = FakeRepo(), FakeStarter()
    off = SimpleNamespace(crm_deal_category_id=None, crm_adopt_bitrix_leads=False)
    assert await CrmRouter(repo, bitrix(FakeCrm(FALLBACK)), starter, off).route("lead", 9, "ONCRMLEADADD") == "ignored"
    assert repo.adopted == []



async def test_stage_sync_gives_sales_meanings_only_to_the_sales_pipeline() -> None:
    from app.modules.sales.application.services import sync_stage_map

    class Crm:
        async def list_statuses(self, entity_id):
            if entity_id == "STATUS":
                return [{"STATUS_ID": "NEW", "NAME": "New Lead", "SORT": 10}]
            if entity_id == "DEAL_STAGE":
                return [{"STATUS_ID": "NEW", "NAME": "New Deal", "SORT": 10}]
            return [{"STATUS_ID": "C2:NEW", "NAME": "On Boarding", "SORT": 10},
                    {"STATUS_ID": "C2:PREPAYMENT_INVOICE", "NAME": "invite to event", "SORT": 20}]

        async def list_deal_categories(self):
            return [{"id": 0}, {"id": 2}]

    class Repo:
        def __init__(self):
            self.rows = {}

        async def upsert_stage(self, **row):
            self.rows[(row["entity_type"], row["bitrix_stage_id"])] = row["guessed_key"]

    repo = Repo()
    await sync_stage_map(repo, bitrix(Crm()), sales_category_id=0)
    assert repo.rows[("lead", "NEW")] == "new"
    assert repo.rows[("deal", "NEW")] == "new"
    assert repo.rows[("deal", "C2:NEW")] is None
    assert repo.rows[("deal", "C2:PREPAYMENT_INVOICE")] is None
