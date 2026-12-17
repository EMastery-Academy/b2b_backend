"""What sends each WhatsApp message, so that deleting a template never silences a live one.

Counts everything that may still send: the fixed rows (they run when the journey builder is switched
off), every journey's live and draft graph, older graphs customers are still going through, and
marketing's custom flows.
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.modules.sales.application.journey_flows import built_in
from app.modules.sales.application.whatsapp_editor import EVENT_MESSAGES
from app.modules.sales.domain import journey_flows as jf
from app.modules.sales.domain.automation_matrix import ALL_ROWS
from app.modules.sales.domain.whatsapp_catalog import ALIASES, CATALOG

# Keys the sender picks from the situation (workflows/activities.py `_whatsapp_key`).
_CHOSEN = {"meeting_reschedule": ("meeting_missed", "meeting_postponed"),
           "meeting_confirmed": ("sa_booked_card", "meeting_moved")}
Use = dict[str, Any]


def messages_sent_as(key: str) -> list[str]:
    """``lead_welcome`` -> [``sa_welcome``]: the catalog messages behind a step's template key."""
    return [ALIASES.get(name, name) for name in _CHOSEN.get(key, (key,))]


def graph_messages(graph: dict[str, Any] | None) -> set[str]:
    keys = {str((node.get("props") or {}).get("template")) for node in (graph or {}).get("nodes") or []
            if node.get("type") == "whatsapp"}
    return {name for key in keys for name in messages_sent_as(key)}


def collect(settings: Settings, rows: dict[str, dict[str, Any]], running: list[tuple[str, dict[str, Any]]],
            flows: list[dict[str, str]]) -> dict[str, list[Use]]:
    """Message -> its uses: ``{"kind": "journey" | "flow" | "automatic", "key", "name": {"ar", "en"}}``."""
    uses: dict[str, list[Use]] = {}

    def add(message: str, kind: str, key: str, ar: str, en: str) -> None:
        use = {"kind": kind, "key": key, "name": {"ar": ar, "en": en}}
        if use not in uses.setdefault(message, []):
            uses[message].append(use)

    graphs = [*running]
    for key in jf.JOURNEYS:
        row = rows.get(key) or {}
        graphs += [(key, row.get("published") or built_in(key, settings)), (key, row.get("draft") or {})]
    for key, graph in graphs:
        journey = jf.JOURNEYS.get(key)
        for message in graph_messages(graph):
            add(message, "journey", key, journey.title_ar if journey else key, journey.title_en if journey else key)
    for flow in flows:
        for message in messages_sent_as(flow["template"]):
            add(message, "flow", flow["flow_id"], flow["name"], flow["name"])
    automatic = {name for row in ALL_ROWS if row.channel == "whatsapp" for name in messages_sent_as(str(row.message))}
    automatic |= {name for key in EVENT_MESSAGES for name in messages_sent_as(key)}
    if not settings.crm_matrix_only:
        automatic |= set(CATALOG)  # the old fixed sequences send messages from all over the catalog
    for message in automatic - set(uses):
        add(message, "automatic", "sales", "الرسائل التلقائية للمبيعات", "Automatic sales messages")
    return uses


async def message_uses(session: Any, settings: Settings) -> dict[str, list[Use]]:
    """Raises when a source cannot be read: the caller must then refuse to delete."""
    from app.modules.marketing.public import flow_whatsapp_uses
    from app.modules.sales.infrastructure.journey_repository import JourneyRepository

    store = JourneyRepository(session)
    return collect(settings, await store.rows(), await store.running_graphs(), await flow_whatsapp_uses())
