"""Read-only mirror of the B2C backend's Sales Academy data, until the cutover.

Live leads still run on the B2C backend; the ops dashboard reads this backend. While
``CRM_ENABLED`` is false here, the worker refreshes the tables the dashboard shows from B2C's
database every few minutes, in one transaction: the target rows are replaced by the source rows,
so deletes on B2C come across too. The source is either

- ``CRM_B2C_MIRROR_URL``: B2C's database on another server (read-only login). Rows are read over
  that connection first, then written here. The tables are small (under 1 MB in 2026-12).
- ``CRM_B2C_MIRROR_DATABASE``: B2C's database on the same server, copied with INSERT ... SELECT.

The URL wins when both are set.

Turning ``CRM_ENABLED`` on (the cutover) stops the mirror by itself; ``scripts/cutover_from_b2c.py``
then does the final copy.

Safety: nothing here starts work. The reconciler, WhatsApp poller and marketing reconciler only run
with ``CRM_ENABLED`` on. The form notifier runs regardless, so mirrored form submissions get their
retry counters set past every limit: B2C already notified and synced them.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger("app.crm.b2c_mirror")

SCHEMA = "crm"
# What the dashboard shows. Not mirrored: content and settings edited here (templates, email
# documents, flows, site config, app settings), the reconciler's cursor and simulator tables.
MIRRORED = (
    "leads",
    "lead_tags",
    "workflow_executions",
    "workflow_steps",
    "company_pages",
    "form_submissions",
    "inbound_events",
    "marketing_contacts",
    "marketing_runs",
    "marketing_signals",
    "whatsapp_contacts",
    "stage_map",
)
# Column -> SQL put in place of the source value. Past MAX_*_ATTEMPTS: the form notifier skips them.
OVERRIDES: dict[str, dict[str, str]] = {
    "form_submissions": {"notify_attempts": "1000", "bitrix_attempts": "1000"},
}
_NAME = re.compile(r"^[A-Za-z0-9_]{1,128}$")


@dataclass(frozen=True)
class MirrorTable:
    name: str
    columns: tuple[str, ...]
    identity: bool


def valid_database_name(name: str | None) -> bool:
    return bool(name and _NAME.match(name))


def mirror_configured(settings) -> bool:
    """A mirror source is set (URL to another server, or a database on this one)."""
    return bool(getattr(settings, "crm_b2c_mirror_url", "") or settings.crm_b2c_mirror_database)


async def _columns(session: AsyncSession, database: str | None, table: str) -> dict[str, bool]:
    """Writable columns -> is_identity (computed and rowversion columns left out)."""
    prefix = f"[{database}]." if database else ""
    rows = await session.execute(
        text(
            f"""
            SELECT c.name, c.is_identity
            FROM {prefix}sys.columns c
            JOIN {prefix}sys.tables t ON t.object_id = c.object_id
            JOIN {prefix}sys.schemas s ON s.schema_id = t.schema_id
            JOIN {prefix}sys.types ty ON ty.user_type_id = c.user_type_id
            WHERE s.name = :s AND t.name = :t AND c.is_computed = 0 AND ty.name NOT IN ('timestamp', 'rowversion')
            ORDER BY c.column_id
            """
        ),
        {"s": SCHEMA, "t": table},
    )
    return {name: bool(identity) for name, identity in rows.all()}


async def _fk_order(session: AsyncSession, names: tuple[str, ...]) -> list[str]:
    rows = await session.execute(
        text(
            """
            SELECT OBJECT_NAME(fk.parent_object_id), OBJECT_NAME(fk.referenced_object_id)
            FROM sys.foreign_keys fk
            WHERE OBJECT_SCHEMA_NAME(fk.parent_object_id) = :s AND OBJECT_SCHEMA_NAME(fk.referenced_object_id) = :s
            """
        ),
        {"s": SCHEMA},
    )
    parents: dict[str, set[str]] = {name: set() for name in names}
    for child, parent in rows.all():
        if child in parents and parent in parents and child != parent:
            parents[child].add(parent)
    order: list[str] = []
    while len(order) < len(names):
        ready = [n for n in names if n not in order and parents[n] <= set(order)] or [n for n in names if n not in order]
        order.extend(ready)
    return order


async def source_ready(session: AsyncSession, database: str) -> bool:
    """The source exists on this server, is not this database, and has the crm schema."""
    if not valid_database_name(database):
        return False
    row = (await session.execute(text("SELECT DB_ID(:d), DB_NAME()"), {"d": database})).one()
    if row[0] is None or str(row[1]).lower() == database.lower():
        return False
    found = await session.execute(text(f"SELECT COUNT(*) FROM [{database}].sys.schemas WHERE name = :s"), {"s": SCHEMA})
    return bool(found.scalar())


async def remote_source_ready(session: AsyncSession, source: AsyncSession) -> bool:
    """The source connection has the crm schema and is not this very database: mirroring a
    database onto itself would delete every row."""
    probe = text("SELECT CAST(SERVERPROPERTY('ServerName') AS NVARCHAR(256)), DB_NAME()")
    here = tuple(str(v).lower() for v in (await session.execute(probe)).one())
    there = tuple(str(v).lower() for v in (await source.execute(probe)).one())
    if here == there:
        return False
    found = await source.execute(text("SELECT COUNT(*) FROM sys.schemas WHERE name = :s"), {"s": SCHEMA})
    return bool(found.scalar())


async def plan_mirror(
    session: AsyncSession, database: str | None, *, source_session: AsyncSession | None = None
) -> list[MirrorTable]:
    tables: list[MirrorTable] = []
    for name in await _fk_order(session, MIRRORED):
        target = await _columns(session, None, name)
        if source_session is not None:
            source = await _columns(source_session, None, name)
        else:
            source = await _columns(session, database, name)
        shared = tuple(c for c in target if c in source)
        if not target or not source or not shared:
            logger.warning("crm_b2c_mirror_table_skipped", extra={"table": name})
            continue
        tables.append(MirrorTable(name, shared, any(target[c] for c in shared)))
    return tables


def select_list(table: MirrorTable) -> str:
    overrides = OVERRIDES.get(table.name, {})
    return ", ".join(f"{overrides[c]} AS [{c}]" if c in overrides else f"[{c}]" for c in table.columns)


async def mirror_once(
    session: AsyncSession, database: str | None = None, *, source: AsyncSession | None = None
) -> dict[str, int]:
    """Replace the mirrored tables with B2C's rows, in one transaction. Returns rows per table.

    ``source``: a session on B2C's database (another server); else ``database`` on this server.
    """
    if source is not None:
        return await _mirror_remote(session, source)
    if not database or not await source_ready(session, database):
        return {}
    tables = await plan_mirror(session, database)
    await session.commit()  # end the reads' implicit transaction

    async def insert(table: MirrorTable) -> int:
        cols = ", ".join(f"[{c}]" for c in table.columns)
        result = await session.execute(
            text(
                f"INSERT INTO [{SCHEMA}].[{table.name}] ({cols}) "
                f"SELECT {select_list(table)} FROM [{database}].[{SCHEMA}].[{table.name}]"
            )
        )
        return int(result.rowcount or 0)

    return await _replace(session, tables, insert)


async def _mirror_remote(session: AsyncSession, source: AsyncSession) -> dict[str, int]:
    if not await remote_source_ready(session, source):
        return {}
    tables = await plan_mirror(session, None, source_session=source)
    # Read everything first: the target transaction below stays short and never waits on the network.
    rows: dict[str, list[tuple]] = {}
    for table in tables:
        result = await source.execute(text(f"SELECT {select_list(table)} FROM [{SCHEMA}].[{table.name}]"))
        rows[table.name] = [tuple(row) for row in result.all()]
    await source.rollback()  # read-only: end the implicit transaction
    await session.commit()

    async def insert(table: MirrorTable) -> int:
        batch = rows[table.name]
        if not batch:
            return 0
        cols = ", ".join(f"[{c}]" for c in table.columns)
        values = ", ".join(f":p{i}" for i in range(len(table.columns)))
        await session.execute(
            text(f"INSERT INTO [{SCHEMA}].[{table.name}] ({cols}) VALUES ({values})"),
            [{f"p{i}": value for i, value in enumerate(row)} for row in batch],
        )
        return len(batch)

    return await _replace(session, tables, insert)


async def _replace(session: AsyncSession, tables: list[MirrorTable], insert) -> dict[str, int]:
    """Delete children first, insert parents first, all in one transaction."""
    counts: dict[str, int] = {}
    try:
        for table in reversed(tables):
            await session.execute(text(f"DELETE FROM [{SCHEMA}].[{table.name}]"))
        for table in tables:
            if table.identity:
                await session.execute(text(f"SET IDENTITY_INSERT [{SCHEMA}].[{table.name}] ON"))
            counts[table.name] = await insert(table)
            if table.identity:
                await session.execute(text(f"SET IDENTITY_INSERT [{SCHEMA}].[{table.name}] OFF"))
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return counts


__all__ = [
    "MIRRORED",
    "MirrorTable",
    "mirror_configured",
    "mirror_once",
    "plan_mirror",
    "remote_source_ready",
    "select_list",
    "source_ready",
    "valid_database_name",
]
