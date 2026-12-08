"""Ports that keep notification workflows independent of Resend and Temporal."""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from app.modules.messaging.domain.models import OutboundEmail


class EmailSenderPort(Protocol):
    async def send(self, email: OutboundEmail) -> str:
        """Deliver an email and return the provider message id."""
        ...


class NotificationWorkflowPort(Protocol):
    """Start notification workflows from other modules."""

    async def start_invoice_email(
        self, *, order_id: UUID, payment_intent_id: UUID
    ) -> str:
        ...

    async def start_onboarding_greeting(self, *, customer_id: UUID) -> str:
        ...
