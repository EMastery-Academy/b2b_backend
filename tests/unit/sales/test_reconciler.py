"""CrmReconciler: which polled Bitrix changes wake a known lead's journey."""

from types import SimpleNamespace

import pytest

from tests.unit.sales.crm_fakes import bitrix
from app.modules.sales.application.services import CrmReconciler

pytestmark = pytest.mark.anyio

SETTINGS = SimpleNamespace(crm_deal_category_id=0, crm_adopt_bitrix_leads=True, crm_lead_sweep_minutes=0)


class FakeRepo:
    def __init__(self, leads):
        self.leads = leads
        self.cursor = None

    async def leads_pending_start(self, older_than_seconds):
        return []

    async def events_to_retry(self):
        return []

    async def get_cursor(self, entity):
        return None

    async def set_cursor(self, entity, value):
        self.cursor = value

    async def stage_map(self, entity):
        return {"UC_GXBGJR": "meeting", "CONVERTED": "converted"}

    async def get_lead_by_bitrix(self, bitrix_id):
        return self.leads.get(bitrix_id)

    async def update_lead(self, lead_id, **values):
        return None


class FakeCrm:
    def __init__(self, rows):
        self.rows = rows

    async def modified_since(self, entity, since_iso):
        return self.rows if entity == "lead" else []

    async def get_lead(self, bitrix_id):
        return next((row for row in self.rows if str(row["ID"]) == str(bitrix_id)), None)


class FakeStarter:
    def __init__(self):
        self.signalled = []

    async def signal_lead_journey(self, lead_id):
        self.signalled.append(lead_id)


async def _poll(rows, leads):
    starter = FakeStarter()
    stats = await CrmReconciler(FakeRepo(leads), bitrix(FakeCrm(rows)), starter, SETTINGS).run_once()
    return stats, starter.signalled


async def test_open_lead_wakes_when_only_the_meeting_changed() -> None:
    # Status unchanged (still Meeting Scheduled): the rep moved the appointment.
    rows = [{"ID": "7", "STATUS_ID": "UC_GXBGJR", "DATE_MODIFY": "2026-12-06T11:23:06+03:00"}]
    stats, signalled = await _poll(rows, {7: {"lead_id": "L7", "stage": "meeting"}})
    assert signalled == ["L7"] and stats["leads"] == 1


async def test_closed_lead_with_unchanged_stage_is_left_alone() -> None:
    rows = [{"ID": "8", "STATUS_ID": "CONVERTED", "DATE_MODIFY": "2026-12-06T11:23:06+03:00"}]
    _, signalled = await _poll(rows, {8: {"lead_id": "L8", "stage": "converted"}})
    assert signalled == []


async def test_closed_lead_that_changed_stage_wakes() -> None:
    rows = [{"ID": "9", "STATUS_ID": "UC_GXBGJR", "DATE_MODIFY": "2026-12-06T11:23:06+03:00"}]
    _, signalled = await _poll(rows, {9: {"lead_id": "L9", "stage": "converted"}})
    assert signalled == ["L9"]
