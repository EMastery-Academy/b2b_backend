#!/usr/bin/env python3
"""Move the Sales Academy data from the B2C backend's database into this backend's database.

Two steps, both dry runs unless --apply is given (see CUTOVER.md for the whole runbook):

    cutover_from_b2c.py copy    [--source-url URL | --source-database NAME] [--apply] [--replace]
    cutover_from_b2c.py restart [--apply]

copy
    Copies every ``crm.*`` table the two databases share (leads, journeys and their steps, tags,
    forms, inbound webhooks, WhatsApp contacts, stage map, marketing contacts/signals/runs/templates,
    company pages, email studio documents, site config, custom flows) in foreign-key order, inside
    one transaction on the target. Columns are matched by name: a source column the target lacks,
    or a NOT NULL target column without a default the source lacks, stops the copy before anything
    is written. The target tables must be empty unless --replace (which deletes them first).
    Simulator tables and ``crm.app_settings`` (B2C keeps those settings in env) are skipped.
    Also copies the B2B showcase (``b2c.b2b_companies/stories/stats`` → ``catalog.b2b_*``); like
    email documents, a showcase table already edited here keeps its rows.
    The source is B2C's database: ``SOURCE_DATABASE_URL`` / --source-url (a sync SQLAlchemy URL),
    or --source-database NAME for a database on the same server with this backend's login.

restart
    Run after copy, with this backend's worker running and ``CRM_ENABLED=true``. Hands every open
    journey to this backend's Temporal namespace: open leads and marketing/flow runs go back to
    ``pending_start`` (the reconcilers start them within a minute; their original start time is
    kept as the anchor), and open deal journeys are started with signal-with-start. Steps that
    already ran are skipped because ``crm.workflow_steps`` came across with the copy.

Passwords and URLs are never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import Connection, Engine  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.database import build_engine  # noqa: E402

SCHEMA = "crm"
# Never copied: simulator scratch data, and settings B2C keeps in env (this backend starts empty).
SKIP = frozenset({"sim_calls", "sim_records", "app_settings"})
# Edited in the ops dashboard, which talks to this backend before the cutover: when this side
# already has rows, they win and B2C's are not copied (nor deleted here by --replace).
TARGET_WINS = frozenset(
    {"email_documents", "email_document_versions", "flow_definitions", "flow_versions", "site_config"}
)
# B2C table -> this backend's table, outside the crm schema. Parents first. Always "target wins":
# the showcase is curated in the ops dashboard here.
SHOWCASE: tuple[tuple[str, str, str, str], ...] = (
    ("b2c", "b2b_companies", "catalog", "b2b_companies"),
    ("b2c", "b2b_stories", "catalog", "b2b_stories"),
    ("b2c", "b2b_stats", "catalog", "b2b_stats"),
)
BATCH = 500
# Open journey states (crm.leads.status, crm.workflow_executions.status, crm.marketing_runs.status).
OPEN = ("running", "waiting")


@dataclass(frozen=True)
class Column:
    name: str
    nullable: bool
    identity: bool
    has_default: bool
    skip: bool  # computed or rowversion: never written


@dataclass
class TablePlan:
    name: str
    columns: list[str] = field(default_factory=list)
    target_schema: str = SCHEMA
    source_schema: str = SCHEMA
    source_name: str | None = None  # None = same name as the target
    identity: bool = False
    source_rows: int = 0
    target_rows: int = 0
    problems: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def target(self) -> str:
        return f"[{self.target_schema}].[{self.name}]"

    @property
    def source(self) -> str:
        return f"[{self.source_schema}].[{self.source_name or self.name}]"

    @property
    def label(self) -> str:
        if self.target_schema == SCHEMA and self.source_schema == SCHEMA:
            return self.name
        return f"{self.target_schema}.{self.name} <- {self.source_schema}.{self.source_name or self.name}"


# --------------------------------------------------------------------------- introspection


def _tables(conn: Connection, schema: str = SCHEMA) -> set[str]:
    rows = conn.execute(
        text("SELECT t.name FROM sys.tables t JOIN sys.schemas s ON s.schema_id = t.schema_id WHERE s.name = :s"),
        {"s": schema},
    )
    return {row[0] for row in rows}


def _columns(conn: Connection, table: str, schema: str = SCHEMA) -> list[Column]:
    rows = conn.execute(
        text(
            """
            SELECT c.name, c.is_nullable, c.is_identity, CASE WHEN c.default_object_id <> 0 THEN 1 ELSE 0 END,
                   CASE WHEN c.is_computed = 1 OR ty.name IN ('timestamp', 'rowversion') THEN 1 ELSE 0 END
            FROM sys.columns c
            JOIN sys.tables t ON t.object_id = c.object_id
            JOIN sys.schemas s ON s.schema_id = t.schema_id
            JOIN sys.types ty ON ty.user_type_id = c.user_type_id
            WHERE s.name = :s AND t.name = :t
            ORDER BY c.column_id
            """
        ),
        {"s": schema, "t": table},
    )
    return [Column(r[0], bool(r[1]), bool(r[2]), bool(r[3]), bool(r[4])) for r in rows]


def _count(conn: Connection, table: str, schema: str = SCHEMA) -> int:
    return int(conn.execute(text(f"SELECT COUNT_BIG(*) FROM [{schema}].[{table}]")).scalar() or 0)


def _fk_order(conn: Connection, names: set[str]) -> list[str]:
    """Parents before children (target's foreign keys inside the schema); ties by name."""
    rows = conn.execute(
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
    for child, parent in rows:
        if child in names and parent in names and child != parent:
            parents[child].add(parent)
    order: list[str] = []
    done: set[str] = set()
    while len(order) < len(names):
        ready = sorted(n for n in names if n not in done and parents[n] <= done)
        if not ready:  # a cycle: fall back to name order for the rest
            ready = sorted(n for n in names if n not in done)
        for name in ready:
            order.append(name)
            done.add(name)
    return order


# --------------------------------------------------------------------------- copy


def plan_copy(source: Connection, target: Connection) -> list[TablePlan]:
    source_tables, target_tables = _tables(source), _tables(target)
    plans: list[TablePlan] = []
    for name in _fk_order(target, (target_tables - SKIP)):
        plan = TablePlan(name)
        plans.append(plan)
        plan.target_rows = _count(target, name)
        if name in TARGET_WINS and plan.target_rows:
            plan.source_rows = _count(source, name) if name in source_tables else 0
            plan.note = "kept: edited in the dashboard on this backend (B2C rows not copied)"
            continue
        if name not in source_tables:
            plan.note = "not in source (B2C has no such table yet): left empty"
            continue
        _match_columns(source, target, plan)
    plans.extend(plan_showcase(source, target))
    for name in sorted((source_tables & SKIP) | (source_tables - target_tables - SKIP)):
        plan = TablePlan(name, note="skipped" if name in SKIP else "source only: target has no such table")
        plan.source_rows = _count(source, name)
        if name not in SKIP and plan.source_rows:
            plan.problems.append("rows would be lost: target has no such table (missing migration?)")
        plans.append(plan)
    return plans


def _match_columns(source: Connection, target: Connection, plan: TablePlan) -> None:
    """Columns copied by name; flags data loss and NOT NULL target columns the source can't fill."""
    src = {c.name: c for c in _columns(source, plan.source_name or plan.name, plan.source_schema) if not c.skip}
    tgt = [c for c in _columns(target, plan.name, plan.target_schema) if not c.skip]
    tgt_names = {c.name for c in tgt}
    plan.columns = [c.name for c in tgt if c.name in src]
    plan.identity = any(c.identity for c in tgt if c.name in src)
    plan.source_rows = _count(source, plan.source_name or plan.name, plan.source_schema)
    lost = sorted(set(src) - tgt_names)
    if lost and plan.source_rows:
        plan.problems.append(f"source columns missing in target (data would be lost): {', '.join(lost)}")
    required = [c.name for c in tgt if c.name not in src and not c.nullable and not c.has_default and not c.identity]
    if required and plan.source_rows:
        plan.problems.append(f"target NOT NULL columns without default absent in source: {', '.join(required)}")


def plan_showcase(source: Connection, target: Connection) -> list[TablePlan]:
    plans: list[TablePlan] = []
    for source_schema, source_name, target_schema, name in SHOWCASE:
        plan = TablePlan(name, target_schema=target_schema, source_schema=source_schema, source_name=source_name)
        plans.append(plan)
        if name not in _tables(target, target_schema):
            plan.note = "target has no such table (missing migration?)"
            if source_name in _tables(source, source_schema) and _count(source, source_name, source_schema):
                plan.problems.append("rows would be lost: target has no such table")
            continue
        plan.target_rows = _count(target, name, target_schema)
        in_source = source_name in _tables(source, source_schema)
        if plan.target_rows:
            plan.source_rows = _count(source, source_name, source_schema) if in_source else 0
            plan.note = "kept: curated in the dashboard on this backend (B2C rows not copied)"
            continue
        if not in_source:
            plan.note = "not in source: left empty"
            continue
        _match_columns(source, target, plan)
    return plans


def run_copy(source: Connection, target: Connection, plans: list[TablePlan], *, replace: bool) -> None:
    copyable = [p for p in plans if p.columns]
    if replace:
        for plan in reversed(copyable):
            target.execute(text(f"DELETE FROM {plan.target}"))
    for plan in copyable:
        cols = ", ".join(f"[{c}]" for c in plan.columns)
        params = ", ".join(f":p{i}" for i in range(len(plan.columns)))
        insert = text(f"INSERT INTO {plan.target} ({cols}) VALUES ({params})")
        if plan.identity:
            target.execute(text(f"SET IDENTITY_INSERT {plan.target} ON"))
        result = source.execution_options(stream_results=True).execute(text(f"SELECT {cols} FROM {plan.source}"))
        while batch := result.fetchmany(BATCH):
            target.execute(insert, [{f"p{i}": value for i, value in enumerate(row)} for row in batch])
        if plan.identity:
            target.execute(text(f"SET IDENTITY_INSERT {plan.target} OFF"))
        copied = _count(target, plan.name, plan.target_schema)
        if copied != plan.source_rows:
            raise RuntimeError(f"{plan.label}: copied {copied} rows, source has {plan.source_rows}")
        print(f"  copied {plan.label}: {copied}")


def _print_plan(plans: list[TablePlan]) -> None:
    width = max(len(p.label) for p in plans)
    print(f"{'table'.ljust(width)}  source  target  note")
    for p in plans:
        note = "; ".join(filter(None, [p.note, *p.problems]))
        print(f"{p.label.ljust(width)}  {p.source_rows:>6}  {p.target_rows:>6}  {note}")


def _source_engine(args: argparse.Namespace) -> Engine:
    settings = get_settings()
    url = args.source_url or os.environ.get("SOURCE_DATABASE_URL")
    if url:
        return create_engine(url, pool_pre_ping=True)
    if args.source_database:
        if settings.database_url:
            raise SystemExit("--source-database needs DATABASE_* parts, not DATABASE_URL: pass --source-url instead")
        return build_engine(settings.model_copy(update={"database_name": args.source_database}))
    raise SystemExit("Give the B2C database: SOURCE_DATABASE_URL, --source-url or --source-database")


def copy_command(args: argparse.Namespace) -> int:
    source_engine = _source_engine(args)
    target_engine = build_engine(get_settings())
    if source_engine.url.render_as_string(hide_password=False) == target_engine.url.render_as_string(hide_password=False):
        raise SystemExit("Source and target are the same database")
    with source_engine.connect() as source, target_engine.connect() as target:
        plans = plan_copy(source, target)
        _print_plan(plans)
        problems = [p for p in plans if p.problems]
        if problems:
            print(f"\nStopped: {len(problems)} table(s) need attention (above). Nothing was written.")
            return 2
        busy = [p.label for p in plans if p.columns and p.target_rows]
        if busy and not args.replace:
            print(f"\nStopped: target tables already have rows ({', '.join(busy)}). Use --replace to overwrite.")
            return 2
        total = sum(p.source_rows for p in plans if p.columns)
        if not args.apply:
            print(f"\nDry run: {total} rows would be copied. Re-run with --apply.")
            return 0
        print(f"\nCopying {total} rows in one transaction...")
        target.rollback()  # end the read-only transaction the planning reads opened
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
    print("Done. Next: start this backend's worker with CRM_ENABLED=true, then run `restart`.")
    return 0


# --------------------------------------------------------------------------- restart


def restart_plan(conn: Connection) -> dict[str, list]:
    marks = ", ".join(f"'{s}'" for s in OPEN)
    leads = conn.execute(text(f"SELECT lead_id FROM crm.leads WHERE status IN ({marks})")).scalars().all()
    deals = conn.execute(
        text(
            f"""
            SELECT DISTINCT bitrix_entity_id FROM crm.workflow_executions
            WHERE kind = N'deal' AND status IN ({marks}) AND bitrix_entity_id IS NOT NULL
            """
        )
    ).scalars().all()
    runs = conn.execute(text(f"SELECT workflow_id FROM crm.marketing_runs WHERE status IN ({marks})")).scalars().all()
    return {"leads": list(leads), "deals": [d for d in deals if d is not None], "runs": list(runs)}


async def _signal_deals(deal_ids: list[int]) -> int:
    from app.modules.sales.infrastructure.temporal import LazyCrmStarter

    starter = LazyCrmStarter(get_settings())
    started = 0
    for deal_id in deal_ids:
        try:
            await starter.signal_deal_journey(int(deal_id))
            started += 1
        except Exception as exc:  # noqa: BLE001 - report and carry on
            print(f"  deal {deal_id}: {type(exc).__name__}: {str(exc)[:160]}", file=sys.stderr)
    return started


def restart_command(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = build_engine(settings)
    with engine.connect() as conn:
        plan = restart_plan(conn)
    if not args.apply:
        engine.dispose()
    print(f"open lead journeys: {len(plan['leads'])}, open deal journeys: {len(plan['deals'])}, open marketing/flow runs: {len(plan['runs'])}")
    if not args.apply:
        print("Dry run. Re-run with --apply (this backend's worker must be running with CRM_ENABLED=true).")
        return 0
    if not settings.crm_enabled:
        raise SystemExit("CRM_ENABLED is false here: journeys would not run. Turn it on first.")
    marks = ", ".join(f"'{s}'" for s in OPEN)
    with engine.begin() as conn:
        # The reconciler only picks pending leads older than 30 s; created_at is the lead's own age.
        leads = conn.execute(text(f"UPDATE crm.leads SET status = N'pending_start' WHERE status IN ({marks})")).rowcount
        runs = conn.execute(
            text(f"UPDATE crm.marketing_runs SET status = N'pending_start' WHERE status IN ({marks})")
        ).rowcount
    # Close the ODBC pool before Temporal's runtime starts: a pool left open at exit aborts the process.
    engine.dispose()
    print(f"  leads set to pending_start: {leads}; marketing/flow runs set to pending_start: {runs}")
    # Temporal runs in a child process: its runtime and an ODBC driver used earlier in the same
    # process can abort the interpreter at exit.
    done = subprocess.run(
        [sys.executable, __file__, "signal-deals", *map(str, plan["deals"])], capture_output=True, text=True
    )
    sys.stdout.write(done.stderr)
    started = int(done.stdout.strip().splitlines()[-1]) if done.returncode == 0 and done.stdout.strip() else 0
    print(f"  deal journeys started: {started}/{len(plan['deals'])}")
    print("The sales and marketing reconcilers start the pending ones within a minute; watch /admin/crm/runs.")
    return 0 if started == len(plan["deals"]) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    copy = sub.add_parser("copy", help="Copy crm.* rows from the B2C database")
    copy.add_argument("--source-url", help="B2C database as a sync SQLAlchemy URL (or env SOURCE_DATABASE_URL)")
    copy.add_argument("--source-database", help="B2C database name on this backend's server")
    copy.add_argument("--apply", action="store_true", help="Write (default: dry run)")
    copy.add_argument("--replace", action="store_true", help="Delete target rows first")
    restart = sub.add_parser("restart", help="Hand open journeys to this backend")
    restart.add_argument("--apply", action="store_true", help="Restart (default: dry run)")
    signal = sub.add_parser("signal-deals", help=argparse.SUPPRESS)
    signal.add_argument("deal_ids", nargs="*", type=int)
    args = parser.parse_args()
    if args.command == "signal-deals":
        print(asyncio.run(_signal_deals(args.deal_ids)), flush=True)
        sys.stderr.flush()
        # The work is done; skip interpreter teardown, where the native runtimes sometimes abort.
        os._exit(0)
    return copy_command(args) if args.command == "copy" else restart_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
