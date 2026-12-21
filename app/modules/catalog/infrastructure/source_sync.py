"""Local copy of the B2B library's source tables.

The library (courses, tracks, trainers, services) reads the LMS mirror in B2C's database. With
``CATALOG_SYNC_ENABLED`` (default on), the worker's ``catalog`` module copies those tables into
this database every ``CATALOG_SYNC_INTERVAL_SECONDS``, under the same schema and table names, and
requests read the copy (``database.get_source_session``). No request then waits on B2C's database,
and the library keeps serving the last copy when B2C is unreachable.

Each pass reads every table from the source first, then, in one transaction here, (re)creates a
table whose columns changed and replaces its rows. About 15k rows / 11 MB in 2026-12.
Trainer and instructor tables copy only the columns the library shows (no email, phone, CV).

The source is SQL Server (RDS, until 2026-12-21) or PostgreSQL (B2C's cluster since then): column
types are read from the source's catalog and created here as the closest SQL Server type.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger("app.catalog.source_sync")


@dataclass(frozen=True)
class SourceTable:
    schema: str
    name: str
    # None = every column; else only these (data minimisation).
    columns: tuple[str, ...] | None = None

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


SOURCE_TABLES: tuple[SourceTable, ...] = (
    SourceTable("legacy", "B2B_DEF_Course"),
    SourceTable("legacy", "B2B_COU_Info"),
    SourceTable("legacy", "B2B_COU_Units"),
    SourceTable("legacy", "MAS_B2B_SubLibrary"),
    SourceTable("legacy", "MAS_B2B_SUL_Courses"),
    SourceTable("legacy", "MAS_COU_Categories"),
    SourceTable("legacy", "MAS_COU_IN_Categories"),
    SourceTable("legacy", "MAS_COU_Trainers"),
    SourceTable("legacy", "MAS_DEF_Trainers", ("Id", "name", "profileImage", "active")),
    SourceTable("legacy", "MAS_DEF_Consultancy"),
    SourceTable("legacy", "MAS_COU_Curriculum"),
    SourceTable("b2c", "instructors", ("lms_instructor_id", "avatar_url")),
)

STATUS_TABLE = "catalog.source_sync"
NOT_IN_SOURCE = "source table not found"
_SIZED = {"char", "varchar", "nchar", "nvarchar", "binary", "varbinary"}
_SCALED = {"decimal", "numeric"}
_PRECISION = {"datetime2", "time", "datetimeoffset"}
# PostgreSQL type (information_schema.columns.data_type) -> SQL Server type of the copy.
_FROM_POSTGRES = {
    "smallint": "smallint",
    "integer": "int",
    "bigint": "bigint",
    "boolean": "bit",
    "real": "real",
    "double precision": "float",
    "numeric": "decimal",
    "text": "nvarchar",
    "character varying": "nvarchar",
    "character": "nchar",
    "uuid": "uniqueidentifier",
    "date": "date",
    "time without time zone": "time",
    "timestamp without time zone": "datetime2",
    "timestamp with time zone": "datetimeoffset",
    "bytea": "varbinary",
}


@dataclass(frozen=True)
class Column:
    name: str
    data_type: str
    max_length: int | None = None
    precision: int | None = None
    scale: int | None = None

    def ddl(self) -> str:
        kind = self.data_type.lower()
        if kind in _SIZED:
            size = "MAX" if self.max_length in (None, -1) else str(self.max_length)
            kind = f"{kind}({size})"
        elif kind in _SCALED:
            kind = f"{kind}({self.precision or 18},{self.scale or 0})"
        elif kind in _PRECISION and self.precision is not None:
            kind = f"{kind}({self.precision})"
        # Everything nullable: the copy must accept whatever the source holds.
        return f"[{self.name}] {kind} NULL"


@dataclass
class SyncResult:
    rows: dict[str, int] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)


def _is_postgres(session: AsyncSession) -> bool:
    bind = getattr(session, "bind", None)
    return getattr(getattr(bind, "dialect", None), "name", None) == "postgresql"


def _quote(name: str, *, postgres: bool) -> str:
    return f'"{name}"' if postgres else f"[{name}]"


def from_postgres(
    name: str, data_type: str, max_length: int | None, precision: int | None, scale: int | None
) -> Column:
    """The SQL Server column that holds a PostgreSQL column's values. Unknown types become text."""
    kind = _FROM_POSTGRES.get(data_type.lower(), "nvarchar")
    if kind in {"nvarchar", "nchar", "varbinary"}:
        # nvarchar(n) holds at most 4000 characters; longer or unbounded text is MAX.
        size = max_length if max_length and max_length <= 4000 else -1
        return Column(name, "nvarchar" if kind == "nchar" and size == -1 else kind, size)
    if kind == "decimal":
        # numeric without a declared precision holds anything: the widest decimal SQL Server has.
        return Column(name, kind, None, precision or 38, scale if precision else 10)
    if kind in _PRECISION:
        return Column(name, kind, None, min(precision if precision is not None else 6, 7))
    return Column(name, kind)


async def source_columns(source: AsyncSession, table: SourceTable) -> list[Column]:
    if _is_postgres(source):
        result = await source.execute(
            text(
                """
                SELECT column_name, data_type, character_maximum_length,
                       COALESCE(numeric_precision, datetime_precision), numeric_scale
                FROM information_schema.columns
                WHERE table_schema = :s AND table_name = :t
                ORDER BY ordinal_position
                """
            ),
            {"s": table.schema, "t": table.name},
        )
        columns = [from_postgres(*r) for r in result.all()]
        return _wanted(table, columns)
    result = await source.execute(
        text(
            """
            SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH,
                   COALESCE(NUMERIC_PRECISION, DATETIME_PRECISION), NUMERIC_SCALE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = :s AND TABLE_NAME = :t
            ORDER BY ORDINAL_POSITION
            """
        ),
        {"s": table.schema, "t": table.name},
    )
    columns = [Column(r[0], r[1], r[2], r[3], r[4]) for r in result.all()]
    return _wanted(table, columns)


def _wanted(table: SourceTable, columns: list[Column]) -> list[Column]:
    if table.columns is not None:
        wanted = {c.lower() for c in table.columns}
        columns = [c for c in columns if c.name.lower() in wanted]
    return columns


async def _target_signature(session: AsyncSession, table: SourceTable) -> list[str]:
    result = await session.execute(
        text(
            """
            SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH,
                   COALESCE(NUMERIC_PRECISION, DATETIME_PRECISION), NUMERIC_SCALE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = :s AND TABLE_NAME = :t
            ORDER BY ORDINAL_POSITION
            """
        ),
        {"s": table.schema, "t": table.name},
    )
    return [Column(r[0], r[1], r[2], r[3], r[4]).ddl() for r in result.all()]


async def _ensure_table(session: AsyncSession, table: SourceTable, columns: list[Column]) -> bool:
    """Create the copy, or recreate it when the source's columns changed. True = (re)created."""
    wanted = [c.ddl() for c in columns]
    if await _target_signature(session, table) == wanted:
        return False
    await session.execute(
        text(f"IF SCHEMA_ID(N'{table.schema}') IS NULL EXEC(N'CREATE SCHEMA [{table.schema}]')")
    )
    await session.execute(
        text(f"IF OBJECT_ID(N'{table.qualified}', N'U') IS NOT NULL DROP TABLE [{table.schema}].[{table.name}]")
    )
    await session.execute(text(f"CREATE TABLE [{table.schema}].[{table.name}] ({', '.join(wanted)})"))
    key = next((c.name for c in columns if c.name.lower() in {"id", "lms_instructor_id"}), None)
    if key:
        await session.execute(
            text(f"CREATE INDEX [IX_{table.name}_{key}] ON [{table.schema}].[{table.name}] ([{key}])")
        )
    return True


async def _record(session: AsyncSession, name: str, *, rows: int | None, error: str | None) -> None:
    await session.execute(
        text(
            f"""
            MERGE {STATUS_TABLE} AS t USING (SELECT :name AS table_name) AS s ON t.table_name = s.table_name
            WHEN MATCHED THEN UPDATE SET attempted_at = SYSUTCDATETIME(), error = :error,
                row_count = CASE WHEN :error IS NULL THEN :rows ELSE t.row_count END,
                synced_at = CASE WHEN :error IS NULL THEN SYSUTCDATETIME() ELSE t.synced_at END
            WHEN NOT MATCHED THEN INSERT (table_name, row_count, synced_at, error)
                VALUES (:name, CASE WHEN :error IS NULL THEN :rows END,
                        CASE WHEN :error IS NULL THEN SYSUTCDATETIME() END, :error);
            """
        ),
        {"name": name, "rows": rows, "error": error[:2000] if error else None},
    )


async def sync_once(session: AsyncSession, source: AsyncSession) -> SyncResult:
    """Copy every source table here. All-or-nothing: on any error nothing changes but the status."""
    result = SyncResult()
    plans: list[tuple[SourceTable, list[Column], list[tuple]]] = []
    postgres = _is_postgres(source)
    for table in SOURCE_TABLES:
        columns = await source_columns(source, table)
        if not columns:
            result.skipped.append(table.qualified)
            continue
        cols = ", ".join(_quote(c.name, postgres=postgres) for c in columns)
        source_name = f"{_quote(table.schema, postgres=postgres)}.{_quote(table.name, postgres=postgres)}"
        rows = (await source.execute(text(f"SELECT {cols} FROM {source_name}"))).all()
        plans.append((table, columns, [tuple(r) for r in rows]))
    await source.rollback()  # read-only: end the implicit transaction
    await session.commit()

    try:
        for table, columns, rows in plans:
            await _ensure_table(session, table, columns)
            await session.execute(text(f"DELETE FROM [{table.schema}].[{table.name}]"))
            if rows:
                names = ", ".join(f"[{c.name}]" for c in columns)
                values = ", ".join(f":p{i}" for i in range(len(columns)))
                await session.execute(
                    text(f"INSERT INTO [{table.schema}].[{table.name}] ({names}) VALUES ({values})"),
                    [{f"p{i}": v for i, v in enumerate(row)} for row in rows],
                )
            result.rows[table.qualified] = len(rows)
        for name, count in result.rows.items():
            await _record(session, name, rows=count, error=None)
        for name in result.skipped:
            await _record(session, name, rows=None, error=NOT_IN_SOURCE)
        await session.commit()
    except Exception as exc:
        await session.rollback()
        try:
            for table, _, _ in plans:
                await _record(session, table.qualified, rows=None, error=f"{type(exc).__name__}: {exc}")
            await session.commit()
        except Exception:  # noqa: BLE001 - the status is best effort; the original error matters
            await session.rollback()
        raise
    return result


async def copy_ready(session: AsyncSession) -> bool:
    """Every source table has been copied at least once, or the source has no such table (the
    library treats b2c.instructors as optional). Requests may then read the copy."""
    if (await session.execute(text(f"SELECT OBJECT_ID(N'{STATUS_TABLE}', N'U')"))).scalar() is None:
        return False
    row = (
        await session.execute(
            text(
                f"SELECT SUM(CASE WHEN synced_at IS NOT NULL THEN 1 ELSE 0 END), "
                f"SUM(CASE WHEN synced_at IS NOT NULL OR error = :missing THEN 1 ELSE 0 END) FROM {STATUS_TABLE}"
            ),
            {"missing": NOT_IN_SOURCE},
        )
    ).one()
    synced, settled = int(row[0] or 0), int(row[1] or 0)
    return synced > 0 and settled >= len(SOURCE_TABLES)


async def sync_status(session: AsyncSession) -> list[dict]:
    if (await session.execute(text(f"SELECT OBJECT_ID(N'{STATUS_TABLE}', N'U')"))).scalar() is None:
        return []
    rows = await session.execute(
        text(f"SELECT table_name, row_count, synced_at, attempted_at, error FROM {STATUS_TABLE} ORDER BY table_name")
    )
    return [
        {
            "table": r[0],
            "rows": r[1],
            "synced_at": _utc(r[2]),
            "attempted_at": _utc(r[3]),
            "error": r[4],
        }
        for r in rows.all()
    ]


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


__all__ = ["SOURCE_TABLES", "Column", "SourceTable", "SyncResult", "copy_ready", "sync_once", "sync_status"]
