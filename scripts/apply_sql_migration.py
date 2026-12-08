#!/usr/bin/env python3
"""Apply an idempotent SQL migration file to the configured database.

The script uses the same Settings object as the app and splits SQL Server
migrations on standalone GO batch separators.

Ledger (platform.schema_migrations, migrations/20270201_platform_foundation.sql):
  apply_sql_migration.py migrations/<file>.sql --record   apply, then record the file
  apply_sql_migration.py --pending                        files without a ledger row
  apply_sql_migration.py --apply-pending                  apply + record every pending file (the
                                                          ledger migration itself is bootstrapped)
  apply_sql_migration.py --baseline migrations/<file>.sql record every file up to <file>
                                                          as applied, without running them
  apply_sql_migration.py --detect migrations/<a>.sql ...  read-only: evaluate each file's
                                                          OBJECT_ID/COL_LENGTH guards and
                                                          report which still need applying
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import re
import sys
from pathlib import Path

from sqlalchemy.exc import OperationalError
from sqlalchemy import text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.database import build_engine
from app.core.config import get_settings


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Apply one SQL migration file.")
    parser.add_argument(
        "file",
        nargs="?",
        default=None,
        help="Migration SQL path.",
    )
    parser.add_argument(
        "--apply-pending",
        action="store_true",
        help="Apply and record every migrations/*.sql file without a ledger row, in name order.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print batches without executing them.",
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="After a successful apply, record the file in platform.schema_migrations.",
    )
    parser.add_argument(
        "--pending",
        action="store_true",
        help="List migrations/*.sql files that have no ledger row, then exit.",
    )
    parser.add_argument(
        "--baseline",
        metavar="FILE",
        help="Record every migration up to and including FILE as applied (nothing is executed).",
    )
    parser.add_argument(
        "--detect",
        nargs="+",
        metavar="FILE",
        help="Read-only: evaluate each file's idempotency guards and report APPLIED/PENDING.",
    )
    parser.add_argument(
        "--host-localhost-fallback",
        action="store_true",
        default=True,
        help="Retry with DATABASE_HOST=127.0.0.1 when Docker service hostname is unreachable.",
    )
    return parser.parse_args()


def split_batches(sql: str) -> list[str]:
    return [
        batch.strip()
        for batch in re.split(r"(?im)^\s*GO\s*;?\s*$", sql)
        if batch.strip()
    ]


MIGRATIONS_DIR = PROJECT_ROOT / "migrations"
LEDGER = "platform.schema_migrations"

# Statements SQL Server refuses to run inside a user transaction.
_NON_TRANSACTIONAL = re.compile(
    r"\b(CREATE|ALTER|DROP)\s+FULLTEXT\s+(CATALOG|INDEX)\b", re.IGNORECASE
)

# Guards every migration uses to stay idempotent; `IS NULL` means "not created yet".
_GUARD = re.compile(
    r"(OBJECT_ID\(\s*N?'[^']+'\s*(?:,\s*N?'[A-Z]+'\s*)?\)"
    r"|COL_LENGTH\(\s*N?'[^']+'\s*,\s*N?'[^']+'\s*\))\s+IS\s+NULL",
    re.IGNORECASE,
)


def migration_files() -> list[Path]:
    return sorted(path for path in MIGRATIONS_DIR.glob("*.sql"))


def checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ledger_rows(connection) -> set[str] | None:
    if connection.execute(text(f"SELECT OBJECT_ID(N'{LEDGER}', N'U')")).scalar() is None:
        return None
    return {row[0] for row in connection.execute(text(f"SELECT filename FROM {LEDGER}"))}


def record(connection, path: Path, *, baseline: bool) -> None:
    connection.execute(
        text(
            f"""
            MERGE {LEDGER} AS target
            USING (SELECT :filename AS filename) AS source ON target.filename = source.filename
            WHEN MATCHED THEN UPDATE SET checksum = :checksum, applied_at = SYSUTCDATETIME()
            WHEN NOT MATCHED THEN INSERT (filename, checksum, applied_by, baseline)
                VALUES (:filename, :checksum, :applied_by, :baseline);
            """
        ),
        {
            "filename": path.name,
            "checksum": checksum(path),
            "applied_by": f"apply_sql_migration:{getpass.getuser()}"[:100],
            "baseline": 1 if baseline else 0,
        },
    )


def detect(engine, files: list[str]) -> int:
    """Evaluate each file's guards; a file is PENDING while any guarded object is missing."""
    pending = 0
    with engine.connect() as connection:
        for name in files:
            path = Path(name)
            guards = sorted({match.group(1) for match in _GUARD.finditer(path.read_text(encoding="utf-8"))})
            if not guards:
                print(f"UNKNOWN  {path.name}: no OBJECT_ID/COL_LENGTH guards; check by hand")
                continue
            missing = [guard for guard in guards if connection.execute(text(f"SELECT {guard}")).scalar() is None]
            status = "PENDING" if missing else "APPLIED"
            pending += bool(missing)
            print(f"{status:8} {path.name}: {len(guards) - len(missing)}/{len(guards)} guarded objects present")
            for guard in missing:
                print(f"           missing: {guard}")
    return pending


def main() -> int:
    args = parse_args()

    if args.pending or args.baseline or args.detect:
        engine = build_engine(get_settings())
        if args.detect:
            detect(engine, args.detect)
            return 0
        with engine.begin() as connection:
            applied = ledger_rows(connection)
            if applied is None:
                print(f"{LEDGER} does not exist; apply migrations/20270201_platform_foundation.sql first")
                return 1
            if args.baseline:
                last = Path(args.baseline).name
                for path in migration_files():
                    if path.name > last:
                        break
                    if path.name not in applied:
                        record(connection, path, baseline=True)
                        print(f"baselined {path.name}")
                return 0
            pending = [path.name for path in migration_files() if path.name not in applied]
            for name in pending:
                print(name)
            print(f"{len(pending)} pending migration(s)")
            return 0

    if args.apply_pending:
        return apply_pending()
    if not args.file:
        print("Give a migration file, or one of --pending / --apply-pending / --baseline / --detect")
        return 2
    path = Path(args.file)
    sql = path.read_text(encoding="utf-8")
    batches = split_batches(sql)
    print(f"Migration: {path}")
    print(f"Batches: {len(batches)}")

    if args.dry_run:
        for index, batch in enumerate(batches, start=1):
            print(f"\n-- batch {index} --")
            print(batch)
        return 0

    settings = get_settings()
    engine = build_engine(settings)
    try:
        apply_batches(engine, batches)
    except OperationalError:
        # `.env` uses the compose service name (`db`); older profiles used `mssql_db`.
        if settings.database_host in {"db", "mssql_db"} and args.host_localhost_fallback:
            print(
                f"Connection failed for DATABASE_HOST={settings.database_host}; "
                "retrying with 127.0.0.1"
            )
            os.environ["DATABASE_HOST"] = "127.0.0.1"
            get_settings.cache_clear()
            engine = build_engine(get_settings())
            apply_batches(engine, batches)
        else:
            raise
    print("Migration applied successfully.")
    if args.record:
        with engine.begin() as connection:
            if ledger_rows(connection) is None:
                print(f"{LEDGER} does not exist; not recorded")
            else:
                record(connection, path, baseline=False)
                print(f"Recorded {path.name} in {LEDGER}.")
    return 0


def apply_pending() -> int:
    engine = build_engine(get_settings())
    with engine.begin() as connection:
        applied = ledger_rows(connection)
    files = migration_files()
    if applied is None:
        # Fresh database: the first file creates the ledger.
        applied = set()
    pending = [path for path in files if path.name not in applied]
    for path in pending:
        print(f"Applying {path.name}")
        apply_batches(engine, split_batches(path.read_text(encoding="utf-8")))
        with engine.begin() as connection:
            if ledger_rows(connection) is None:
                print(f"{LEDGER} does not exist after {path.name}; stopping")
                return 1
            record(connection, path, baseline=False)
    print(f"{len(pending)} migration(s) applied")
    return 0


def apply_batches(engine, batches: list[str]) -> None:
    for index, batch in enumerate(batches, start=1):
        print(f"Applying batch {index}/{len(batches)}")
        if _NON_TRANSACTIONAL.search(batch):
            # Full-text DDL ("cannot be used inside a user transaction", SQL Server 574). Each
            # batch is a single idempotent statement, so running it in autocommit is safe.
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.execute(text(batch))
        else:
            with engine.begin() as connection:
                connection.execute(text(batch))


if __name__ == "__main__":
    raise SystemExit(main())
