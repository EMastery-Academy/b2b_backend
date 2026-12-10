#!/usr/bin/env python3
"""Copy this backend's whole database from another server (phase 4 of SEPARATION.md: mastery_b2b
moves from the shared RDS instance to the B2B server's own SQL Server).

    copy_database.py --source-url URL [--apply] [--replace]      # or env SOURCE_DATABASE_URL

Copies every table of every schema the source has (iam, platform, catalog, crm, ...) into the
same table here, in foreign-key order across schemas, inside one transaction, then checks the row
count of each table. Dry run unless --apply. The target must have run the same migrations (it may
have newer ones); its own migration ledger and tables the source lacks (the catalog's local copy)
are left alone. Target tables that already have rows stop the copy unless --replace (which
deletes them first). Columns are matched by name, with the same safety checks as
cutover_from_b2c.py copy. Passwords and URLs are never printed.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS.parent))
sys.path.insert(0, str(SCRIPTS))

from cutover_from_b2c import TablePlan, _count, _match_columns, _print_plan, run_copy  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Connection  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.database import build_engine  # noqa: E402

# The target keeps its own ledger (it may be ahead of the source).
EXCLUDE = frozenset({("platform", "schema_migrations")})


def user_tables(conn: Connection) -> set[tuple[str, str]]:
    rows = conn.execute(
        text(
            "SELECT s.name, t.name FROM sys.tables t JOIN sys.schemas s ON s.schema_id = t.schema_id "
            "WHERE t.is_ms_shipped = 0"
        )
    )
    return {(r[0], r[1]) for r in rows}


def fk_order(conn: Connection, names: set[tuple[str, str]]) -> list[tuple[str, str]]:
    """Parents before children across schemas (the target's foreign keys); ties by name."""
    rows = conn.execute(
        text(
            """
            SELECT OBJECT_SCHEMA_NAME(fk.parent_object_id), OBJECT_NAME(fk.parent_object_id),
                   OBJECT_SCHEMA_NAME(fk.referenced_object_id), OBJECT_NAME(fk.referenced_object_id)
            FROM sys.foreign_keys fk
            """
        )
    )
    parents: dict[tuple[str, str], set[tuple[str, str]]] = {n: set() for n in names}
    for cs, ct, ps, pt in rows:
        child, parent = (cs, ct), (ps, pt)
        if child in names and parent in names and child != parent:
            parents[child].add(parent)
    order: list[tuple[str, str]] = []
    done: set[tuple[str, str]] = set()
    while len(order) < len(names):
        ready = sorted(n for n in names if n not in done and parents[n] <= done) or sorted(n for n in names if n not in done)
        for name in ready:
            order.append(name)
            done.add(name)
    return order


def plan_database(source: Connection, target: Connection) -> list[TablePlan]:
    source_tables = user_tables(source) - EXCLUDE
    target_tables = user_tables(target)
    plans: list[TablePlan] = []
    for schema, name in fk_order(target, source_tables & target_tables):
        plan = TablePlan(name, target_schema=schema, source_schema=schema)
        plan.target_rows = _count(target, name, schema)
        _match_columns(source, target, plan)
        plans.append(plan)
    for schema, name in sorted(source_tables - target_tables):
        plan = TablePlan(name, target_schema=schema, source_schema=schema, note="source only: target has no such table")
        plan.source_rows = _count(source, name, schema)
        if plan.source_rows:
            plan.problems.append("rows would be lost: run the migrations here first")
        plans.append(plan)
    return plans


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source-url", help="Source database as a sync SQLAlchemy URL (or env SOURCE_DATABASE_URL)")
    parser.add_argument("--apply", action="store_true", help="Write (default: dry run)")
    parser.add_argument("--replace", action="store_true", help="Delete target rows of the copied tables first")
    args = parser.parse_args()
    url = args.source_url or os.environ.get("SOURCE_DATABASE_URL")
    if not url:
        raise SystemExit("Give the source database: --source-url or SOURCE_DATABASE_URL")
    source_engine = create_engine(url, pool_pre_ping=True)
    target_engine = build_engine(get_settings())
    with source_engine.connect() as source, target_engine.connect() as target:
        probe = text("SELECT CAST(SERVERPROPERTY('ServerName') AS NVARCHAR(256)), DB_NAME()")
        if tuple(source.execute(probe).one()) == tuple(target.execute(probe).one()):
            raise SystemExit("Source and target are the same database")
        plans = plan_database(source, target)
        _print_plan(plans)
        if problems := [p for p in plans if p.problems]:
            print(f"\nStopped: {len(problems)} table(s) need attention (above). Nothing was written.")
            return 2
        busy = [p.label for p in plans if p.columns and p.target_rows]
        if busy and not args.replace:
            print(f"\nStopped: target tables already have rows ({', '.join(busy)}). Use --replace to overwrite.")
            return 2
        total = sum(p.source_rows for p in plans if p.columns)
        if not args.apply:
            print(f"\nDry run: {total} rows in {sum(1 for p in plans if p.columns)} tables would be copied. Re-run with --apply.")
            return 0
        print(f"\nCopying {total} rows in one transaction...")
        target.rollback()
        transaction = target.begin()
        try:
            run_copy(source, target, plans, replace=args.replace)
            transaction.commit()
        except Exception:
            transaction.rollback()
            print("Failed: rolled back, the target is unchanged.")
            raise
    source_engine.dispose()
    target_engine.dispose()
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
