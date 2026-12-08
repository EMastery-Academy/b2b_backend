"""Thin notification application services.

The services exist so activities depend on a small, testable seam rather than a
concrete email provider.
"""

from __future__ import annotations

from app.modules.messaging.application.ports import EmailSenderPort
from app.modules.messaging.domain.models import OutboundEmail


class NotificationService:
    def __init__(self, sender: EmailSenderPort) -> None:
        self._sender = sender

    async def send(self, email: OutboundEmail) -> str:
        return await self._sender.send(email)
