"""``WhatsAppSender`` over the SendPulse WhatsApp bot API."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.modules.integrations.domain.models import DeliveryReceipt, WhatsAppTemplateMessage
from app.modules.integrations.infrastructure.sendpulse.client import SendPulseClient


class SendPulseWhatsApp:
    name = "sendpulse"

    def __init__(self, client: SendPulseClient) -> None:
        self._client = client

    async def send_template(self, message: WhatsAppTemplateMessage) -> DeliveryReceipt:
        data = await self._client.send_template(
            phone=message.phone,
            name=message.template,
            language=message.language,
            components=[dict(component) for component in message.components],
        )
        return DeliveryReceipt(provider=self.name, message_id=str(data.get("id") or ""))

    async def contact_by_phone(self, phone: str) -> Mapping[str, Any] | None:
        return await self._client.contact_by_phone(phone)

    async def messages(self, contact_id: str, *, size: int = 20) -> list[Mapping[str, Any]]:
        return list(await self._client.messages(contact_id, size=size))

    async def list_templates(self) -> list[Mapping[str, Any]]:
        return list(await self._client.templates())
