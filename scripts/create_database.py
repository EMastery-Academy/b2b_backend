#!/usr/bin/env python3
"""Create DATABASE_NAME on the configured SQL Server if it does not exist (local/dev setup)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import create_engine, text  # noqa: E402

from app.core.config import get_settings  # noqa: E402


def main() -> int:
    settings = get_settings()
    name = settings.database_name
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        print(f"Refusing unusual database name {name!r}")
        return 1
    master_url = settings.model_copy(update={"database_name": "master", "database_url": None}).sqlalchemy_database_url
    engine = create_engine(master_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        if connection.execute(text("SELECT DB_ID(:name)"), {"name": name}).scalar() is None:
            connection.execute(text(f"CREATE DATABASE [{name}]"))
            print(f"Created database {name}")
        else:
            print(f"Database {name} exists")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
