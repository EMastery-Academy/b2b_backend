"""crm_load_lead on a lead deleted in the CRM: the journey ends for good (cutover 2026-12-10)."""

from contextlib import asynccontextmanager

import pytest
from temporalio.exceptions import ApplicationError

from app.modules.integrations.domain.errors import CrmRecordNotFound
from app.modules.sales.workflows import activities

pytestmark = pytest.mark.anyio


class _Repo:
    updates: list[dict] = []

    def __init__(self, _session) -> None:
        pass

    async def get_lead(self, lead_id):
        return {"lead_id": lead_id, "bitrix_lead_id": 3416}

    async def update_lead(self, lead_id, **changes):
        _Repo.updates.append(changes)


class _GoneCrm:
    async def get(self, ref):
        raise CrmRecordNotFound("Bitrix24 crm.lead.get failed: NOT_FOUND Not found")


async def test_deleted_lead_marks_failed_and_is_not_retried(monkeypatch) -> None:
    @asynccontextmanager
    async def session():
        yield None

    _Repo.updates = []
    monkeypatch.setattr(activities, "_settings", lambda: None)
    monkeypatch.setattr(activities, "_crm", lambda: _GoneCrm())
    monkeypatch.setattr(activities, "_segment", lambda settings, row: None)
    monkeypatch.setattr(activities, "crm_session", session)
    monkeypatch.setattr(activities, "CrmRepository", _Repo)

    with pytest.raises(ApplicationError) as caught:
        await activities.crm_load_lead("lead-1")
    assert caught.value.type == "CrmLeadNotFound"
    assert caught.value.non_retryable
    assert _Repo.updates == [{"status": "failed"}]


class _EmptyCrm:
    async def get(self, ref):
        return None  # the Bitrix adapter maps "Not found" to None


async def test_missing_record_also_ends_the_journey(monkeypatch) -> None:
    @asynccontextmanager
    async def session():
        yield None

    _Repo.updates = []
    monkeypatch.setattr(activities, "_settings", lambda: None)
    monkeypatch.setattr(activities, "_crm", lambda: _EmptyCrm())
    monkeypatch.setattr(activities, "_segment", lambda settings, row: None)
    monkeypatch.setattr(activities, "crm_session", session)
    monkeypatch.setattr(activities, "CrmRepository", _Repo)

    with pytest.raises(ApplicationError) as caught:
        await activities.crm_load_lead("lead-1")
    assert caught.value.type == "CrmLeadNotFound" and caught.value.non_retryable
    assert _Repo.updates == [{"status": "failed"}]
