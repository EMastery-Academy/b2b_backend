"""Local copy of the B2B library's source tables (app/modules/catalog/infrastructure/source_sync.py)."""

import re

import pytest

from app.core.config import get_settings
from app.modules.catalog.infrastructure import database, source_sync
from app.modules.catalog.infrastructure.source_sync import Column, SourceTable
from app.worker import parse_modules

pytestmark = pytest.mark.anyio


class Result:
    def __init__(self, rows=None) -> None:
        self._rows = rows or []

    def all(self):
        return self._rows

    def one(self):
        return self._rows[0]

    def scalar(self):
        return self._rows[0][0] if self._rows else None


INFO = {
    ("legacy", "MAS_DEF_Trainers"): [
        ("Id", "int", None, 10, 0), ("name", "nvarchar", 200, None, None), ("email", "nvarchar", 200, None, None),
        ("phone", "nvarchar", 50, None, None), ("profileImage", "nvarchar", -1, None, None), ("active", "bit", None, None, None),
    ],
    ("legacy", "B2B_DEF_Course"): [("Id", "int", None, 10, 0), ("name", "nvarchar", 500, None, None)],
}
ROWS = {
    "MAS_DEF_Trainers": [(1, "A", "img", True)],
    "B2B_DEF_Course": [(7, "Course"), (8, "Other")],
}


class Source:
    """B2C's database: column metadata and rows for two tables; the rest are missing."""

    def __init__(self) -> None:
        self.selects: list[str] = []
        self.rollbacks = 0

    async def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        if "INFORMATION_SCHEMA.COLUMNS" in sql:
            return Result(INFO.get((params["s"], params["t"]), []))
        match = re.match(r"SELECT (.+) FROM \[(\w+)\]\.\[(\w+)\]$", sql)
        assert match, sql
        self.selects.append(sql)
        return Result(ROWS[match.group(3)])

    async def rollback(self):
        self.rollbacks += 1


class Target:
    """This database: empty at first; records writes."""

    def __init__(self, *, fail_on: str | None = None) -> None:
        self.writes: list[tuple[str, object]] = []
        self.commits = self.rollbacks = 0
        self.fail_on = fail_on

    async def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        if "INFORMATION_SCHEMA.COLUMNS" in sql:
            return Result([])  # nothing copied yet
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("boom")
        self.writes.append((sql, params))
        return Result()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def test_column_ddl_keeps_types_and_makes_everything_nullable() -> None:
    assert Column("name", "nvarchar", 200).ddl() == "[name] nvarchar(200) NULL"
    assert Column("body", "nvarchar", -1).ddl() == "[body] nvarchar(MAX) NULL"
    assert Column("price", "decimal", None, 18, 2).ddl() == "[price] decimal(18,2) NULL"
    assert Column("at", "datetime2", None, 3).ddl() == "[at] datetime2(3) NULL"
    assert Column("Id", "int", None, 10, 0).ddl() == "[Id] int NULL"


def test_trainer_and_instructor_contact_details_are_never_copied() -> None:
    tables = {t.qualified: t for t in source_sync.SOURCE_TABLES}
    trainers, instructors = tables["legacy.MAS_DEF_Trainers"], tables["b2c.instructors"]
    assert trainers.columns and not {"email", "phone", "birthdate", "cvUrl", "notes"} & set(trainers.columns)
    assert instructors.columns == ("lms_instructor_id", "avatar_url")


async def test_sync_reads_first_then_copies_only_allowed_columns() -> None:
    source, target = Source(), Target()
    result = await source_sync.sync_once(target, source)

    assert result.rows == {"legacy.B2B_DEF_Course": 2, "legacy.MAS_DEF_Trainers": 1}
    assert len(result.skipped) == len(source_sync.SOURCE_TABLES) - 2
    assert source.rollbacks == 1  # read-only transaction ended before any write
    trainer_select = next(s for s in source.selects if "MAS_DEF_Trainers" in s)
    assert "email" not in trainer_select and "phone" not in trainer_select
    create = next(sql for sql, _ in target.writes if sql.startswith("CREATE TABLE [legacy].[MAS_DEF_Trainers]"))
    assert "[profileImage] nvarchar(MAX) NULL" in create and "email" not in create
    insert = next(p for sql, p in target.writes if sql.startswith("INSERT INTO [legacy].[B2B_DEF_Course]"))
    assert insert == [{"p0": 7, "p1": "Course"}, {"p0": 8, "p1": "Other"}]
    merges = [p for sql, p in target.writes if sql.startswith("MERGE catalog.source_sync")]
    assert {"name": "legacy.B2B_DEF_Course", "rows": 2, "error": None} in merges
    assert any(p["error"] == source_sync.NOT_IN_SOURCE for p in merges)
    assert target.commits == 2 and target.rollbacks == 0


async def test_sync_is_all_or_nothing() -> None:
    target = Target(fail_on="INSERT INTO [legacy].[MAS_DEF_Trainers]")
    with pytest.raises(RuntimeError):
        await source_sync.sync_once(target, Source())
    assert target.rollbacks == 1
    # The failure is recorded for every table of the pass (best effort, after the rollback).
    errors = [p for sql, p in target.writes if sql.startswith("MERGE") and p["error"]]
    assert errors and all("boom" in p["error"] for p in errors[-2:])


class StatusSession:
    def __init__(self, synced: int, settled: int, exists: bool = True) -> None:
        self.synced, self.settled, self.exists = synced, settled, exists

    async def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        if "OBJECT_ID" in sql:
            return Result([(1 if self.exists else None,)])
        return Result([(self.synced, self.settled)])


@pytest.mark.parametrize(
    ("synced", "settled", "exists", "ready"),
    [
        (12, 12, True, True),
        (11, 12, True, True),  # one table missing in the source (b2c.instructors is optional)
        (11, 11, True, False),  # one table never copied
        (0, 12, True, False),  # nothing copied at all
        (12, 12, False, False),  # migration not applied
    ],
)
async def test_copy_is_ready_once_every_table_is_settled(synced, settled, exists, ready) -> None:
    assert await source_sync.copy_ready(StatusSession(synced, settled, exists)) is ready


async def test_requests_read_the_copy_only_when_enabled_configured_and_ready(monkeypatch) -> None:
    async def ready(_session):
        return True

    monkeypatch.setattr(source_sync, "copy_ready", ready)
    monkeypatch.setattr(database, "_copy_state", {"ready": False, "checked_at": float("-inf")})
    base = get_settings().model_copy(update={"catalog_source_url": None, "legacy_database_url": "mssql+aioodbc://r@h/db"})
    assert not await database.use_local_copy(base.model_copy(update={"catalog_sync_enabled": False}))
    assert not await database.use_local_copy(base.model_copy(update={"legacy_database_url": None}))

    class Session:
        def __init__(self, *_a, **_k): ...
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(database, "AsyncSession", Session)
    monkeypatch.setattr(database, "get_async_engine", lambda: None)
    assert await database.use_local_copy(base.model_copy(update={"catalog_sync_enabled": True}))


def test_sync_source_prefers_catalog_source_url() -> None:
    base = get_settings()
    both = base.model_copy(update={"catalog_source_url": "mssql+aioodbc://a@h/x", "legacy_database_url": "mssql+aioodbc://b@h/y"})
    assert database.sync_source_url(both) == "mssql+aioodbc://a@h/x"
    only_legacy = both.model_copy(update={"catalog_source_url": None})
    assert database.sync_source_url(only_legacy) == "mssql+aioodbc://b@h/y"


def test_catalog_is_a_worker_module_and_sync_is_on_by_default() -> None:
    assert parse_modules("catalog") == ["catalog"]
    assert type(get_settings()).model_fields["catalog_sync_enabled"].default is True


def test_source_table_names() -> None:
    assert SourceTable("legacy", "X").qualified == "legacy.X"


def test_postgres_types_become_the_closest_sql_server_type() -> None:
    pg = source_sync.from_postgres
    assert pg("Id", "integer", None, 32, 0).ddl() == "[Id] int NULL"
    assert pg("name", "text", None, None, None).ddl() == "[name] nvarchar(MAX) NULL"
    assert pg("code", "character varying", 50, None, None).ddl() == "[code] nvarchar(50) NULL"
    assert pg("long", "character varying", 8000, None, None).ddl() == "[long] nvarchar(MAX) NULL"
    assert pg("active", "boolean", None, None, None).ddl() == "[active] bit NULL"
    assert pg("hours", "double precision", None, 53, None).ddl() == "[hours] float NULL"
    assert pg("price", "numeric", None, 18, 2).ddl() == "[price] decimal(18,2) NULL"
    assert pg("any", "numeric", None, None, None).ddl() == "[any] decimal(38,10) NULL"
    assert pg("at", "timestamp without time zone", None, 6, None).ddl() == "[at] datetime2(6) NULL"
    assert pg("id", "uuid", None, None, None).ddl() == "[id] uniqueidentifier NULL"
    assert pg("doc", "jsonb", None, None, None).ddl() == "[doc] nvarchar(MAX) NULL"


class Dialect:
    name = "postgresql"


class Bind:
    dialect = Dialect()


PG_INFO = {
    ("legacy", "MAS_DEF_Trainers"): [
        ("Id", "integer", None, 32, 0), ("name", "text", None, None, None), ("email", "text", None, None, None),
        ("profileImage", "text", None, None, None), ("active", "boolean", None, None, None),
    ],
    ("legacy", "B2B_DEF_Course"): [("Id", "integer", None, 32, 0), ("name", "text", None, None, None)],
}


class PostgresSource(Source):
    """B2C's PostgreSQL: lower-case catalog, double-quoted names."""

    bind = Bind()

    async def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        if "information_schema.columns" in sql:
            assert "INFORMATION_SCHEMA" not in sql
            return Result(PG_INFO.get((params["s"], params["t"]), []))
        match = re.match(r'SELECT (.+) FROM "(\w+)"\."(\w+)"$', sql)
        assert match, sql
        assert "[" not in match.group(1)
        self.selects.append(sql)
        return Result(ROWS[match.group(3)])


async def test_sync_reads_a_postgres_source() -> None:
    source, target = PostgresSource(), Target()
    result = await source_sync.sync_once(target, source)

    assert result.rows == {"legacy.B2B_DEF_Course": 2, "legacy.MAS_DEF_Trainers": 1}
    trainer_select = next(s for s in source.selects if "MAS_DEF_Trainers" in s)
    assert trainer_select == 'SELECT "Id", "name", "profileImage", "active" FROM "legacy"."MAS_DEF_Trainers"'
    create = next(sql for sql, _ in target.writes if sql.startswith("CREATE TABLE [legacy].[MAS_DEF_Trainers]"))
    assert create.endswith("([Id] int NULL, [name] nvarchar(MAX) NULL, [profileImage] nvarchar(MAX) NULL, [active] bit NULL)")


def test_postgres_source_urls_use_psycopg() -> None:
    assert database._async_url("postgresql://r@h:6432/db") == "postgresql+psycopg://r@h:6432/db"
    assert database._async_url("postgresql+psycopg://r@h/db") == "postgresql+psycopg://r@h/db"
    assert database._async_url("mssql+pyodbc://r@h/db") == "mssql+aioodbc://r@h/db"
