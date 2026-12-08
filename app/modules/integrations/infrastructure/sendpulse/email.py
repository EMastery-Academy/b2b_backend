"""``EmailSender`` over the SendPulse SMTP service (never retried: a timeout may have sent it)."""

from __future__ import annotations

from app.modules.integrations.domain.models import DeliveryReceipt
from app.modules.integrations.infrastructure.sendpulse.client import SendPulseClient
from app.modules.messaging.domain.models import OutboundEmail


class SendPulseEmailSender:
    name = "sendpulse"

    def __init__(self, client: SendPulseClient, *, from_email: str, from_name: str | None = None,
                 reply_to: str | None = None) -> None:
        self._client = client
        self._from_email = from_email
        self._from_name = from_name
        self._reply_to = reply_to

    async def send(self, email: OutboundEmail) -> DeliveryReceipt:
        message_id = await self._client.send_email(
            to_email=email.to,
            to_name=None,
            from_email=email.from_email or self._from_email,
            from_name=email.from_name or self._from_name,
            subject=email.subject,
            html=email.html,
            text=email.text or "",
            reply_to=email.reply_to or self._reply_to,
        )
        return DeliveryReceipt(provider=self.name, message_id=message_id)
