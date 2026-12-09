"""Marketing's entry in the email studio library: automation emails and their copy."""

from __future__ import annotations

from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.marketing.domain.automations import AUTOMATIONS, Action, template_keys
from app.modules.marketing.infrastructure.repositories import MarketingRepository
from app.modules.messaging.application.email_catalog import EmailSource


def _used_by() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for a in AUTOMATIONS.values():
        for r in a.rows:
            if r.action == Action.EMAIL:
                out.setdefault(r.message, []).append(f"{a.key} · {a.title}")
    return out


async def _copy_rows(session: AsyncSession) -> list[dict[str, Any]]:
    return await MarketingRepository(session).list_marketing_templates()


def email_source() -> EmailSource:
    return EmailSource(name="marketing", used_by=_used_by, keys=template_keys, copy_rows=_copy_rows)
