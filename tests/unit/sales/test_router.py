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
        self.updates = []

    async def update_lead(self, lead_id, **values):
        self.updates.append((lead_id, values))

    async def stage_map(self, entity):
        return {"UC_NOANS1": "no_answer"}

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
        self.woken = []

    async def signal_lead_journey(self, lead_id):
        self.signalled.append(lead_id)

    async def wake_lead_journey(self, lead_id):
        self.woken.append(lead_id)
        return True


SETTINGS = SimpleNamespace(crm_deal_category_id=None, crm_adopt_bitrix_leads=True)
FALLBACK = {
    "SOURCE_DESCRIPTION": "B2B Sales Academy — booking form (fallback)",
    "EMAIL": [{"VALUE": "sara@elite.sa"}],
    "PHONE": [{"VALUE": "+966500000001"}],
    "TITLE": "Elite",
}


async def test_known_lead_is_signalled() -> None:
    starter = FakeStarter()
    record = {"STATUS_ID": "NEW", "NAME": "Sara", "EMAIL": [{"VALUE": "sara@elite.sa"}]}
    row = {"lead_id": "L5", "full_name": "Sara", "email": "sara@elite.sa", "stage": "new", "status": "running"}
    router = CrmRouter(FakeRepo(by_bitrix={5: row}), bitrix(FakeCrm(record)), starter, SETTINGS)
    assert await router.route("lead", 5, "ONCRMLEADUPDATE") == "signalled"
    assert starter.signalled == ["L5"]


async def test_rep_edits_are_copied_onto_the_lead_row(monkeypatch) -> None:
    published = []

    async def publish_now(event):
        published.append(event)
        return 1

    monkeypatch.setattr("app.platform.events.publish_now", publish_now)
    record = {"STATUS_ID": "UC_NOANS1", "NAME": "Sara", "LAST_NAME": "Ali", "COMPANY_TITLE": "Elite Co",
              "EMAIL": [{"VALUE": "new@elite.sa"}], "PHONE": [{"VALUE": "+966511111111"}], "ASSIGNED_BY_ID": "16"}
    row = {"lead_id": "L5", "full_name": "Sara", "email": "old@elite.sa", "phone": "+966500000001",
           "company": "Elite", "stage": "new", "status": "running", "assigned_user_id": 14}
    repo, starter = FakeRepo(by_bitrix={5: row}), FakeStarter()
    assert await CrmRouter(repo, bitrix(FakeCrm(record)), starter, SETTINGS).route("lead", 5, "ONCRMLEADUPDATE") == "signalled"
    assert repo.updates == [("L5", {"full_name": "Sara Ali", "email": "new@elite.sa", "phone": "+966511111111",
                                    "company": "Elite Co", "bitrix_status_id": "UC_NOANS1", "stage": "no_answer",
                                    "assigned_user_id": 16})]
    assert published and published[0].name == "sales.contact_snapshot"
    assert published[0].payload["email"] == "new@elite.sa"
    assert starter.signalled == ["L5"]


async def test_empty_crm_values_never_wipe_the_row() -> None:
    record = {"STATUS_ID": "NEW", "EMAIL": [], "PHONE": []}
    row = {"lead_id": "L5", "full_name": "Sara", "email": "sara@elite.sa", "phone": "+966500000001",
           "company": "Elite", "stage": "new", "status": "running"}
    repo = FakeRepo(by_bitrix={5: row})
    await CrmRouter(repo, bitrix(FakeCrm(record)), FakeStarter(), SETTINGS).route("lead", 5, "ONCRMLEADUPDATE")
    assert all("email" not in values and "phone" not in values for _, values in repo.updates)


async def test_deleted_lead_is_marked_and_never_restarted() -> None:
    row = {"lead_id": "L5", "stage": "new", "status": "running"}
    repo, starter = FakeRepo(by_bitrix={5: row}), FakeStarter()
    assert await CrmRouter(repo, bitrix(FakeCrm(None)), starter, SETTINGS).route("lead", 5, "ONCRMLEADDELETE") == "signalled"
    assert repo.updates == [("L5", {"status": "deleted", "stage": "junk"})]
    assert starter.signalled == [] and starter.woken == ["L5"]


async def test_events_for_an_already_deleted_lead_are_ignored() -> None:
    row = {"lead_id": "L5", "stage": "junk", "status": "deleted"}
    repo, starter = FakeRepo(by_bitrix={5: row}), FakeStarter()
    assert await CrmRouter(repo, bitrix(FakeCrm(None)), starter, SETTINGS).route("lead", 5, "ONCRMLEADUPDATE") == "ignored"
    assert repo.updates == [] and starter.signalled == [] and starter.woken == []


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

        async def prune_stages(self, **kw):
            self.pruned = [*getattr(self, "pruned", []), kw]
            return 0

        async def upsert_stage(self, **row):
            self.rows[(row["entity_type"], row["bitrix_stage_id"])] = row["guessed_key"]

    repo = Repo()
    await sync_stage_map(repo, bitrix(Crm()), sales_category_id=0)
    assert repo.rows[("lead", "NEW")] == "new"
    assert repo.rows[("deal", "NEW")] == "new"
    assert repo.rows[("deal", "C2:NEW")] is None
    assert repo.rows[("deal", "C2:PREPAYMENT_INVOICE")] is None
