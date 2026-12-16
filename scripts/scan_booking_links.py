"""Read-only: where does stored copy still link the retired Bitrix booking page?

    python scripts/scan_booking_links.py

Looks at email-studio documents (draft and published), marketing copy, flows (draft and running
version), stored settings and the live WhatsApp templates. Prints keys only; changes nothing.
"""

from __future__ import annotations

import asyncio

from sqlalchemy import text

from app.core.config import get_settings
from app.modules.integrations.infrastructure.sendpulse.client import get_sendpulse_client
from app.modules.sales.infrastructure.database import crm_session

MATCH = "({c} LIKE '%bitrix24.site%' OR {c} LIKE '%b24form%' OR {c} LIKE '%{{booking_url}}%')"
SOURCES = {
    "email document (draft)": ("crm.email_documents", "template_key", "draft_json"),
    "email document (published)": ("crm.email_documents", "template_key", "published_json"),
    "marketing copy (button)": ("crm.marketing_templates", "template_key", "button_url"),
    "marketing copy (lines)": ("crm.marketing_templates", "template_key", "lines_json"),
    "setting (stored)": ("crm.app_settings", "setting_key", "value_json"),
    "flow (draft)": ("crm.flow_definitions", "name", "draft_json"),
    "flow (published)": (
        "crm.flow_versions v JOIN crm.flow_definitions d ON d.flow_id = v.flow_id AND d.published_version = v.version",
        "d.name", "v.graph_json"),
}


async def main() -> None:
    for label, (table, key, column) in SOURCES.items():
        async with crm_session() as session:
            try:
                total = (await session.execute(text(f"SELECT COUNT(*) FROM {table}"))).scalar()
                rows = (await session.execute(text(f"SELECT {key} FROM {table} WHERE {MATCH.format(c=column)}"))).scalars().all()
                print(f"{label}: {len(rows)} of {total} {list(rows)}")
            except Exception as exc:  # noqa: BLE001 - report and go on with the next source
                print(f"{label}: not checked ({type(exc).__name__}: {str(exc)[:120]})")
    settings = get_settings()
    for name, value in settings.model_dump().items():
        if isinstance(value, str) and ("bitrix24.site" in value or "b24form" in value):
            print(f"setting: {name.upper()}")
    live = await get_sendpulse_client(settings).templates()
    hits = [(t.get("name"), t.get("status")) for t in live if "bitrix24.site" in str(t) or "b24form" in str(t)]
    print(f"WhatsApp templates: {len(hits)} of {len(live)} {hits}")


if __name__ == "__main__":
    asyncio.run(main())
