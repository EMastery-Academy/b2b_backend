"""Resend email sender: ``messaging``'s ``EmailSenderPort`` (returns the id) and the neutral
``EmailSender`` port (``ResendSender``, returns a ``DeliveryReceipt``).

Uses the async Resend SDK (``resend[async]``) with the ``RESEND_ACCESS_KEY``
setting. The API is fail-closed: sending without a configured key raises
immediately instead of silently dropping a notification.
"""

from __future__ import annotations

import logging

import resend

from app.core.config import Settings
from app.core.errors import IntegrationUnavailableError
from app.modules.integrations.domain.models import DeliveryReceipt
from app.modules.messaging.domain.models import OutboundEmail

logger = logging.getLogger("app.notifications.resend")


class ResendEmailSender:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def send(self, email: OutboundEmail) -> str:
        api_key = (self._settings.resend_access_key or "").strip()
        if not api_key:
            raise IntegrationUnavailableError(
                "RESEND_ACCESS_KEY is not configured; cannot send notifications"
            )

        params: resend.Emails.SendParams = {
            "from": email.from_header(
                self._settings.notifications_from_email,
                self._settings.notifications_from_name,
            ),
            "to": [email.to],
            "subject": email.subject,
            "html": email.html,
        }
        if email.text:
            params["text"] = email.text
        reply_to = email.reply_to or self._settings.notifications_reply_to
        if reply_to:
            params["reply_to"] = reply_to
        if email.tags:
            params["tags"] = email.tags
        if email.headers:
            params["headers"] = dict(email.headers)
        if email.attachments:
            params["attachments"] = [
                {
                    "filename": attachment.filename,
                    "content": list(attachment.content),
                    "content_type": attachment.content_type,
                }
                for attachment in email.attachments
            ]

        resend.api_key = api_key
        response = await resend.Emails.send_async(params)
        message_id = response.get("id") if isinstance(response, dict) else None
        logger.info(
            "notification_email_sent",
            extra={
                "to": email.to,
                "subject": email.subject,
                "message_id": message_id,
            },
        )
        return message_id or ""


class ResendSender:
    name = "resend"

    def __init__(self, settings: Settings) -> None:
        self._inner = ResendEmailSender(settings)

    async def send(self, email: OutboundEmail) -> DeliveryReceipt:
        return DeliveryReceipt(provider=self.name, message_id=await self._inner.send(email))
