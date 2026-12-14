"""Ports the CRM use cases depend on. Infrastructure adapters implement them."""

from __future__ import annotations

from typing import Any, Protocol

from app.modules.integrations.application.ports import CrmProvider


# The sales CRM is the provider-neutral port from the integrations module (Bitrix24 today).
CrmPort = CrmProvider


class WorkflowStarterPort(Protocol):
    """Starts or wakes the durable journeys (Temporal)."""

    async def start_lead_journey(self, lead_id: str) -> str: ...
    async def signal_lead_journey(self, lead_id: str) -> None: ...
    async def wake_lead_journey(self, lead_id: str) -> bool: ...
    async def signal_deal_journey(self, bitrix_deal_id: int) -> str: ...
    async def notify_lead_reply(self, lead_id: str) -> bool: ...
    async def notify_deal_reply(self, bitrix_deal_id: int) -> bool: ...


class WhatsAppPort(Protocol):
    """WhatsApp provider (SendPulse bot). Only the reads the reply poller needs."""

    async def messages(self, contact_id: str, *, size: int = 20) -> list[dict[str, Any]]: ...
