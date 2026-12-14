"""Lead sweep: leads deleted or edited in Bitrix while no webhook reached us are caught by re-reading them."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.modules.integrations.domain.errors import CrmRecordNotFound
from app.modules.integrations.domain.models import CrmRecord, EntityKind, EntityRef
from app.modules.sales.application.services import (
    SWEEP_CURSOR,
    CrmReconciler,
    sweep_leads,
)
from app.modules.sales.infrastructure.dashboard_queries import SalesDashboardQueries

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Repo:
    def __init__(self, rows) -> None:
        self.rows = {row["lead_id"]: row for row in rows}
        self.cursors: dict = {}

    async def leads_to_sweep(self, *, limit):
        return [dict(r) for r in self.rows.values() if r["status"] != "deleted" and r["bitrix_lead_id"]][:limit]

    async def update_lead(self, lead_id, **changes):
        self.rows[lead_id].update(changes)

    async def stage_map(self, entity):
        return {}

    async def get_cursor(self, entity):
        return self.cursors.get(entity)

    async def set_cursor(self, entity, value):
        self.cursors[entity] = value


class Crm:
    def __init__(self, records, broken=()) -> None:
        self.records = records
        self.broken = set(broken)
        self.reads = 0

    async def get(self, ref):
        self.reads += 1
        if ref.id in self.broken:
            raise RuntimeError("bitrix 503")
        if ref.id not in self.records:
            raise CrmRecordNotFound(ref.id)
        return self.records[ref.id]


class Starter:
    def __init__(self) -> None:
        self.woken: list[str] = []

    async def wake_lead_journey(self, lead_id):
        self.woken.append(lead_id)
        return True


def _row(lead_id, bitrix_id, **extra):
    return {"lead_id": lead_id, "bitrix_lead_id": bitrix_id, "status": "running", "stage": "new",
            "full_name": "Old", "email": None, "phone": None, "company": None, "assigned_user_id": None, **extra}


def _record(bitrix_id, **fields):
    return CrmRecord(ref=EntityRef(EntityKind.LEAD, str(bitrix_id)), **fields)


async def test_sweep_marks_deleted_copies_edits_and_never_guesses_on_errors() -> None:
    repo = Repo([
        _row("A", 1),                       # deleted in Bitrix
        _row("B", 2),                       # renamed in Bitrix
        _row("C", 3),                       # Bitrix error: left alone
        _row("D", 4, status="deleted"),     # already deleted: not read again
    ])
    crm = Crm({"2": _record(2, first_name="New", last_name="Name")}, broken={"3"})
    starter = Starter()

    stats = await sweep_leads(repo, crm, starter)

    assert {k: stats[k] for k in ("checked", "deleted", "updated", "errors")} == {
        "checked": 2, "deleted": 1, "updated": 1, "errors": 1}
    assert stats["deleted_leads"] == [{"lead_id": "A", "bitrix_lead_id": 1, "name": "Old"}]
    assert repo.rows["A"]["status"] == "deleted" and repo.rows["A"]["stage"] == "junk"
    assert repo.rows["B"]["full_name"] == "New Name"
    assert repo.rows["C"]["status"] == "running"
    assert starter.woken == ["A"]
    assert crm.reads == 3


async def test_reconciler_sweeps_once_per_interval() -> None:
    repo = Repo([_row("A", 1)])
    settings = SimpleNamespace(crm_lead_sweep_minutes=60)
    reconciler = CrmReconciler.__new__(CrmReconciler)
    reconciler._repo, reconciler._crm, reconciler._starter, reconciler._settings = repo, Crm({}), Starter(), settings

    assert await reconciler._sweep_if_due() == 1
    assert repo.rows["A"]["status"] == "deleted"
    repo.rows["A"]["status"] = "running"
    assert await reconciler._sweep_if_due() == 0  # not due yet
    repo.cursors[SWEEP_CURSOR] = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=61)
    assert await reconciler._sweep_if_due() == 1
    settings.crm_lead_sweep_minutes = 0
    repo.cursors.clear()
    assert await reconciler._sweep_if_due() == 0


class Session:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def execute(self, statement, params=None):
        self.sql.append(str(statement))
        return SimpleNamespace(scalar=lambda: 0, scalar_one=lambda: 0,
                               mappings=lambda: SimpleNamespace(all=list, first=lambda: None))


async def test_lists_and_counts_leave_deleted_leads_out_unless_asked() -> None:
    session = Session()
    queries = SalesDashboardQueries(session)
    await queries.list_leads(limit=10, offset=0)
    assert "l.status <> N'deleted'" in session.sql[0]
    session.sql.clear()
    await queries.list_leads(limit=10, offset=0, status="deleted")
    assert "<> N'deleted'" not in session.sql[0] and "l.status = :status" in session.sql[0]
    session.sql.clear()
    await queries.leads_by_stage()
    assert "status <> N'deleted'" in session.sql[0]
