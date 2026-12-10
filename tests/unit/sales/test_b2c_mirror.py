"""Read-only mirror of B2C's Sales Academy rows until the cutover (app/modules/sales/infrastructure/b2c_mirror.py)."""

import asyncio
import re

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import get_settings
from app.modules.sales.infrastructure import b2c_mirror
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.presentation import admin_router

pytestmark = pytest.mark.anyio

COLUMNS = {
    "leads": [("lead_id", False), ("company", False)],
    "lead_tags": [("id", True), ("lead_id", False), ("tag", False)],
    "form_submissions": [("submission_id", False), ("status", False), ("notify_attempts", False), ("bitrix_attempts", False)],
}


class Result:
    def __init__(self, rows=None, rowcount=0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def all(self):
        return self._rows

    def one(self):
        return self._rows[0]

    def scalar(self):
        return self._rows[0][0] if self._rows else None


class FakeSession:
    """Answers the mirror's catalog reads; records every write."""

    def __init__(self, *, source_exists=True, current_db="mastery_b2b", fail_on=None) -> None:
        self.source_exists, self.current_db, self.fail_on = source_exists, current_db, fail_on
        self.writes: list[str] = []
        self.commits = self.rollbacks = 0

    async def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        params = params or {}
        if sql.startswith("SELECT DB_ID"):
            return Result([(5 if self.source_exists else None, self.current_db)])
        if "sys.schemas WHERE name" in sql:
            return Result([(1,)])
        if "sys.foreign_keys" in sql:
            return Result([("lead_tags", "leads")])
        if "sys.columns" in sql:
            return Result(COLUMNS.get(params["t"], []))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("boom")
        self.writes.append(sql)
        match = re.match(r"INSERT INTO \[crm\]\.\[(\w+)\]", sql)
        return Result(rowcount=len(match.group(1)) if match else 0)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def test_database_name_is_an_identifier() -> None:
    assert b2c_mirror.valid_database_name("mastery_b2c")
    for bad in ("", None, "x]; DROP TABLE crm.leads--", "a b", "a.b"):
        assert not b2c_mirror.valid_database_name(bad)


def test_mirrored_tables_leave_dashboard_content_alone() -> None:
    for kept in ("marketing_templates", "email_documents", "flow_definitions", "site_config", "app_settings", "sync_cursor"):
        assert kept not in b2c_mirror.MIRRORED
    assert {"leads", "workflow_steps", "company_pages", "stage_map"} <= set(b2c_mirror.MIRRORED)


def test_form_retry_counters_are_pushed_past_every_limit() -> None:
    table = b2c_mirror.MirrorTable("form_submissions", ("submission_id", "status", "notify_attempts", "bitrix_attempts"), False)
    assert b2c_mirror.select_list(table) == "[submission_id], [status], 1000 AS [notify_attempts], 1000 AS [bitrix_attempts]"


async def test_mirror_replaces_rows_children_first_in_one_transaction() -> None:
    session = FakeSession()
    counts = await b2c_mirror.mirror_once(session, "mastery_b2c")
    deletes = [w for w in session.writes if w.startswith("DELETE")]
    inserts = [w for w in session.writes if w.startswith("INSERT")]
    # Children deleted before parents, parents inserted before children.
    assert deletes.index("DELETE FROM [crm].[lead_tags]") < deletes.index("DELETE FROM [crm].[leads]")
    order = [i.split("[")[2].rstrip("] ").split("]")[0] for i in inserts]
    assert order.index("leads") < order.index("lead_tags")
    assert "FROM [mastery_b2c].[crm].[leads]" in inserts[0]
    assert "1000 AS [notify_attempts]" in next(i for i in inserts if "form_submissions" in i)
    # Identity insert switched on and off around the identity table only.
    on = session.writes.index("SET IDENTITY_INSERT [crm].[lead_tags] ON")
    assert session.writes[on + 1].startswith("INSERT INTO [crm].[lead_tags]")
    assert session.writes[on + 2] == "SET IDENTITY_INSERT [crm].[lead_tags] OFF"
    # Tables without columns on both sides are skipped, not half-copied.
    assert set(counts) == {"leads", "lead_tags", "form_submissions"}
    assert session.rollbacks == 0 and session.commits == 2


async def test_mirror_rolls_back_on_error() -> None:
    session = FakeSession(fail_on="INSERT INTO [crm].[lead_tags]")
    with pytest.raises(RuntimeError):
        await b2c_mirror.mirror_once(session, "mastery_b2c")
    assert session.rollbacks == 1 and session.commits == 1


@pytest.mark.parametrize("kwargs", [{"source_exists": False}, {"current_db": "mastery_b2c"}])
async def test_mirror_does_nothing_without_a_separate_source(kwargs) -> None:
    session = FakeSession(**kwargs)
    assert await b2c_mirror.mirror_once(session, "mastery_b2c") == {}
    assert session.writes == []


async def test_worker_loop_mirrors_only_while_crm_is_off(monkeypatch) -> None:
    from app.modules.sales import worker

    calls: list[str] = []

    async def fake_mirror(session, database=None, *, source=None):
        calls.append(database)
        return {"leads": 1}

    monkeypatch.setattr(b2c_mirror, "mirror_once", fake_mirror)

    class Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr("app.modules.sales.infrastructure.database.crm_session", lambda: Session())
    for enabled, expected in ((False, ["mastery_b2c"]), (True, [])):
        calls.clear()
        settings = get_settings().model_copy(
            update={"crm_enabled": enabled, "crm_b2c_mirror_database": "mastery_b2c", "crm_b2c_mirror_url": ""}
        )
        monkeypatch.setattr(worker, "get_settings", lambda s=settings: s)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run_b2c_mirror(settings, stop))
        await asyncio.sleep(0.05)
        stop.set()
        await task
        assert calls == expected


# ------------------------------------------------------------- another server (CRM_B2C_MIRROR_URL)


class RemoteTarget(FakeSession):
    """The b2b database: answers the identity probe, records writes with their parameters."""

    def __init__(self, *, ident=("b2b-sql", "mastery_b2b"), fail_on=None) -> None:
        super().__init__(fail_on=fail_on)
        self.ident = ident
        self.params: dict[str, list] = {}

    async def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        if "SERVERPROPERTY('ServerName')" in sql:
            return Result([self.ident])
        result = await super().execute(statement, params if isinstance(params, dict) else None)
        if sql.startswith("INSERT"):
            self.params[sql] = params
        return result


class RemoteSource:
    """B2C's database on another server: schema, columns and rows; never written."""

    ROWS = {
        "leads": [("L1", "Acme"), ("L2", "Beta")],
        "lead_tags": [(10, "L1", "hot")],
        "form_submissions": [("S1", "sent", 1000, 1000)],
    }

    def __init__(self, *, ident=("rds-host", "mastery_b2c"), has_schema=True) -> None:
        self.ident, self.has_schema = ident, has_schema
        self.selects: list[str] = []
        self.rollbacks = 0

    async def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        params = params or {}
        if "SERVERPROPERTY('ServerName')" in sql:
            return Result([self.ident])
        if "sys.schemas WHERE name" in sql:
            return Result([(1 if self.has_schema else 0,)])
        if "sys.columns" in sql:
            return Result(COLUMNS.get(params["t"], []))
        if sql.startswith("SELECT") and "FROM [crm]." in sql:
            self.selects.append(sql)
            table = re.search(r"FROM \[crm\]\.\[(\w+)\]", sql).group(1)
            return Result(self.ROWS.get(table, []))
        raise AssertionError(f"unexpected source statement: {sql}")

    async def rollback(self):
        self.rollbacks += 1


async def test_remote_mirror_reads_first_then_replaces_in_one_transaction() -> None:
    target, source = RemoteTarget(), RemoteSource()
    counts = await b2c_mirror.mirror_once(target, source=source)

    assert counts == {"leads": 2, "lead_tags": 1, "form_submissions": 1}
    # Overrides are applied in the source SELECT, so B2C's counters never come across.
    assert any("1000 AS [notify_attempts]" in s for s in source.selects)
    assert source.rollbacks == 1  # read-only transaction ended
    # Same ordering and identity handling as the same-server mirror.
    deletes = [w for w in target.writes if w.startswith("DELETE")]
    assert deletes.index("DELETE FROM [crm].[lead_tags]") < deletes.index("DELETE FROM [crm].[leads]")
    on = target.writes.index("SET IDENTITY_INSERT [crm].[lead_tags] ON")
    assert target.writes[on + 1].startswith("INSERT INTO [crm].[lead_tags]")
    assert target.writes[on + 2] == "SET IDENTITY_INSERT [crm].[lead_tags] OFF"
    # Rows travel as parameters, one dict per row.
    leads_insert = next(k for k in target.params if k.startswith("INSERT INTO [crm].[leads]"))
    assert "VALUES (:p0, :p1)" in leads_insert
    assert target.params[leads_insert] == [{"p0": "L1", "p1": "Acme"}, {"p0": "L2", "p1": "Beta"}]
    assert target.rollbacks == 0 and target.commits == 2


async def test_remote_mirror_rolls_back_on_error() -> None:
    target = RemoteTarget(fail_on="INSERT INTO [crm].[lead_tags]")
    with pytest.raises(RuntimeError):
        await b2c_mirror.mirror_once(target, source=RemoteSource())
    assert target.rollbacks == 1


@pytest.mark.parametrize(
    "source",
    [RemoteSource(ident=("B2B-SQL", "MASTERY_B2B")), RemoteSource(has_schema=False)],
    ids=["same-database", "no-crm-schema"],
)
async def test_remote_mirror_refuses_itself_and_sources_without_crm(source) -> None:
    target = RemoteTarget()
    assert await b2c_mirror.mirror_once(target, source=source) == {}
    assert target.writes == [] and source.selects == []


async def test_worker_prefers_the_url_over_the_database(monkeypatch) -> None:
    from contextlib import asynccontextmanager

    from app.modules.sales import worker

    calls: list[tuple] = []

    async def fake_mirror(session, database=None, *, source=None):
        calls.append((database, source))
        return {"leads": 1}

    @asynccontextmanager
    async def fake_crm_session():
        yield "target"

    @asynccontextmanager
    async def fake_source(url):
        yield f"source:{url}"

    monkeypatch.setattr(b2c_mirror, "mirror_once", fake_mirror)
    monkeypatch.setattr("app.modules.sales.infrastructure.database.crm_session", fake_crm_session)
    monkeypatch.setattr("app.modules.sales.infrastructure.database.mirror_source_session", fake_source)
    settings = get_settings().model_copy(
        update={"crm_enabled": False, "crm_b2c_mirror_url": "mssql+aioodbc://r@rds/mastery_b2c", "crm_b2c_mirror_database": "mastery_b2c"}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_b2c_mirror(settings, stop))
    await asyncio.sleep(0.05)
    stop.set()
    await task
    assert calls == [(None, "source:mssql+aioodbc://r@rds/mastery_b2c")]


def test_mirror_counts_as_configured_with_only_a_url() -> None:
    base = get_settings().model_copy(update={"crm_b2c_mirror_database": "", "crm_b2c_mirror_url": ""})
    assert not b2c_mirror.mirror_configured(base)
    assert b2c_mirror.mirror_configured(base.model_copy(update={"crm_b2c_mirror_url": "mssql+aioodbc://r@h/db"}))
    assert admin_router._mirror_active(base.model_copy(update={"crm_enabled": False, "crm_b2c_mirror_url": "mssql+aioodbc://r@h/db"}))


# ---------------------------------------------------------------------- router


def _app(monkeypatch, *, crm_enabled: bool) -> FastAPI:
    app = FastAPI()
    app.include_router(admin_router.router)
    app.dependency_overrides[admin_router._write] = lambda: object()
    app.dependency_overrides[admin_router.get_settings] = lambda: get_settings().model_copy(
        update={"crm_enabled": crm_enabled, "crm_b2c_mirror_database": "mastery_b2c"}
    )

    async def no_session():
        yield None

    app.dependency_overrides[get_crm_session] = no_session
    return app


async def test_page_writes_are_refused_while_mirroring(monkeypatch) -> None:
    app = _app(monkeypatch, crm_enabled=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        created = await http.post("/admin/crm/pages", json={"bitrix_deal_id": 7, "kind": "offer"})
        revoked = await http.post("/admin/crm/pages/ABC/revoke")
    assert created.status_code == 409 and "cutover" in created.json()["detail"]
    assert revoked.status_code == 409


def test_mirror_is_active_only_with_a_source_and_crm_off() -> None:
    base = get_settings()
    assert admin_router._mirror_active(base.model_copy(update={"crm_enabled": False, "crm_b2c_mirror_database": "mastery_b2c"}))
    assert not admin_router._mirror_active(base.model_copy(update={"crm_enabled": True, "crm_b2c_mirror_database": "mastery_b2c"}))
    assert not admin_router._mirror_active(base.model_copy(update={"crm_enabled": False, "crm_b2c_mirror_database": ""}))
