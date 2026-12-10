"""Run the cutover's two admin calls without a dashboard login (CUTOVER.md §4.3–4.4).

    python scripts/cutover_admin.py snapshot   # = POST /admin/crm/marketing/snapshot
    python scripts/cutover_admin.py stages     # = POST /admin/crm/stages/sync

Calls the same endpoint functions, with this backend's settings and database.
"""

from __future__ import annotations

import argparse
import asyncio

from app.core.config import get_settings
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.presentation import admin_router


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["snapshot", "stages"])
    args = parser.parse_args()
    async for session in get_crm_session():
        if args.action == "snapshot":
            print(await admin_router.publish_marketing_snapshot(None, session))
        else:
            rows = await admin_router.sync_stages(None, session, get_settings())
            print(f"{len(rows)} stage(s) mapped")
            for row in rows:
                print(f"  {row.entity_type} {row.bitrix_stage_id} -> {row.semantic_key}")


if __name__ == "__main__":
    asyncio.run(main())
