"""WhatsApp reply polling: notice customers who answered our templates.

The SendPulse bot has a single webhook that belongs to another integration, so instead of
receiving events we read the latest messages of the contacts the journeys messaged (only
while ``watch_until`` is ahead, a few hundred at most). A new inbound message:

1. signals the lead/deal journey (``customer_replied``): automated chasers stop;
2. adds a Bitrix timeline comment with the reply;
3. creates a task for the responsible rep.

Each step is best effort; the watermark (``last_inbound_seen_at``) moves only forward, so a
reply is reported once.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.core.config import Settings
from app.modules.sales.application.ports import CrmPort, WhatsAppPort, WorkflowStarterPort
from app.modules.sales.domain.policies import BusinessCalendar, iso

if TYPE_CHECKING:
    from app.modules.sales.infrastructure.repositories import CrmRepository

logger = logging.getLogger("app.crm.whatsapp")

INBOUND = 1  # SendPulse message direction: 1 = from the customer, 2 = from the bot


def parse_time(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10_000_000_000 else value
        return datetime.fromtimestamp(seconds, tz=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def message_text(message: dict[str, Any]) -> str:
    """Readable text of an inbound message (text, button reply, or its type)."""
    data = message.get("data")
    if isinstance(data, dict):
        text = data.get("text")
        if isinstance(text, dict) and text.get("body"):
            return str(text["body"])
        if isinstance(text, str) and text:
            return text
        button = data.get("button")
        if isinstance(button, dict) and button.get("text"):
            return str(button["text"])
        interactive = data.get("interactive")
        if isinstance(interactive, dict):
            for key in ("button_reply", "list_reply"):
                reply = interactive.get(key)
                if isinstance(reply, dict) and reply.get("title"):
                    return str(reply["title"])
    return f"[{message.get('type') or 'message'}]"


def new_replies(messages: list[dict[str, Any]], since: datetime | None) -> list[tuple[datetime, dict[str, Any]]]:
    """Inbound messages strictly newer than ``since``, oldest first."""
    found = []
    for message in messages:
        if message.get("direction") != INBOUND:
            continue
        at = parse_time(message.get("created_at"))
        if at is None or (since is not None and at <= since):
            continue
        found.append((at, message))
    return sorted(found, key=lambda item: item[0])


class WhatsAppReplyPoller:
    def __init__(
        self,
        repo: "CrmRepository",
        whatsapp: WhatsAppPort,
        crm: CrmPort,
        starter: WorkflowStarterPort,
        settings: Settings,
        *,
        calendar: BusinessCalendar | None = None,
    ) -> None:
        self._repo = repo
        self._whatsapp = whatsapp
        self._crm = crm
        self._starter = starter
        self._settings = settings
        self._calendar = calendar or BusinessCalendar()

    async def run_once(self, *, now: datetime | None = None, limit: int = 200) -> dict[str, int]:
        now = now or datetime.now(UTC)
        stats = {"checked": 0, "replies": 0, "errors": 0}
        for row in await self._repo.watched_whatsapp_contacts(now=now, limit=limit):
            stats["checked"] += 1
            try:
                messages = await self._whatsapp.messages(str(row["sendpulse_contact_id"]), size=20)
            except Exception:
                stats["errors"] += 1
                logger.warning("crm_whatsapp_poll_failed", extra={"phone_tail": str(row["phone"])[-4:]})
                continue
            replies = new_replies(messages, _aware(row.get("last_inbound_seen_at")))
            if not replies:
                await self._repo.mark_whatsapp_polled(row["phone"], polled_at=now)
                continue
            newest = replies[-1][0]
            text = " / ".join(message_text(message) for _, message in replies)[:480]
            await self._handle_reply(row, text, len(replies))
            await self._repo.mark_whatsapp_polled(
                row["phone"], polled_at=now, last_inbound_seen_at=newest, reply_text=text, new_replies=len(replies)
            )
            stats["replies"] += 1
        return stats

    async def _handle_reply(self, row: dict[str, Any], text: str, count: int) -> None:
        deal_id = row.get("bitrix_deal_id")
        lead_bitrix_id = row.get("bitrix_lead_id")
        targets: list[tuple[str, int]] = []
        if deal_id:
            targets.append(("deal", int(deal_id)))
        if lead_bitrix_id:
            targets.append(("lead", int(lead_bitrix_id)))
        # Tell every journey this contact belongs to; closed ones are not restarted.
        try:
            if deal_id:
                await self._starter.notify_deal_reply(int(deal_id))
            if row.get("lead_id"):
                await self._starter.notify_lead_reply(str(row["lead_id"]))
        except Exception:
            logger.warning("crm_whatsapp_reply_signal_failed", extra={"deal_id": deal_id, "lead_id": row.get("lead_id")})
        if not targets:
            return
        entity, entity_id = targets[0]  # the deal when there is one: that is where the rep works
        try:
            record = (await self._crm.get_deal(entity_id)) if entity == "deal" else (await self._crm.get_lead(entity_id))
        except Exception:
            record = None
        record = record or {}
        label = f"{count} رسائل" if count > 1 else "رسالة"
        try:
            await self._crm.add_comment(
                entity_type=entity, entity_id=entity_id, text=f"💬 ردّ العميل على واتساب ({label}): «{text}»"
            )
        except Exception:
            logger.warning("crm_whatsapp_reply_comment_failed", extra={"entity": entity, "id": entity_id})
        responsible = record.get("ASSIGNED_BY_ID")
        if not str(responsible or "").isdigit():
            return
        title = record.get("TITLE") or record.get("COMPANY_TITLE") or f"#{entity_id}"
        try:
            await self._crm.add_task(
                title=f"العميل ردّ على واتساب — {title}",
                description=(
                    f"ردّ العميل على رسالة واتساب الآلية:\n«{text}»\n\n"
                    "توقفت رسائل المتابعة الآلية لهذه المرحلة. تابع معه شخصيًا من SendPulse أو بالاتصال.\n"
                    f"https://{self._settings.bitrix24_domain}/crm/{entity}/details/{entity_id}/"
                ),
                responsible_id=int(responsible),
                deadline_iso=iso(self._calendar.add_business_hours(datetime.now(UTC), 2)),
                bindings=[f"{'D' if entity == 'deal' else 'L'}_{entity_id}"],
            )
        except Exception:
            logger.warning("crm_whatsapp_reply_task_failed", extra={"entity": entity, "id": entity_id})
