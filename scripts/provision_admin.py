#!/usr/bin/env python3
"""Create (or reset) an admin account.

    uv run python scripts/provision_admin.py --email you@example.com [--scopes '*'] [--name "Full Name"]

The password is read from ADMIN_PASSWORD or prompted; it is never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from sqlmodel.ext.asyncio.session import AsyncSession  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.database import dispose_async_engine, get_async_engine  # noqa: E402
from app.modules.identity.application.passwords import PasswordHasher  # noqa: E402
from app.modules.identity.application.services import (  # noqa: E402
    IdentityService,
    normalize_email,
    validate_password,
    validate_scopes,
)
from app.modules.identity.application.tokens import TokenService  # noqa: E402
from app.modules.identity.infrastructure.repositories import SQLIdentityRepository  # noqa: E402


async def run(email: str, name: str | None, scopes: list[str], password: str) -> None:
    settings = get_settings()
    hasher = PasswordHasher(settings.identity_password_pbkdf2_iterations)
    try:
        async with AsyncSession(get_async_engine()) as session:
            repo = SQLIdentityRepository(session)
            existing = await repo.get_user_by_email(normalize_email(email))
            if existing:
                await repo.update_user(
                    existing.user.admin_user_id,
                    password_hash=hasher.hash(password),
                    scopes=validate_scopes(scopes),
                    status="active",
                )
                print(f"Updated admin {existing.user.email}")
                return
            service = IdentityService(repo, TokenService(settings), hasher)
            user = await service.create_user(email=email, full_name=name, password=password, scopes=scopes)
            print(f"Created admin {user.email} ({user.admin_user_id}) scopes={sorted(user.scopes)}")
    finally:
        await dispose_async_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--email", required=True)
    parser.add_argument("--name")
    parser.add_argument("--scopes", default="*", help="Comma list; '*' = everything.")
    args = parser.parse_args()
    password = os.environ.get("ADMIN_PASSWORD") or getpass.getpass("Password: ")
    validate_password(password)
    asyncio.run(run(args.email, args.name, [s for s in args.scopes.split(",") if s], password))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
