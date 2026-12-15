"""Messaging (email + WhatsApp delivery) settings."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings


class MessagingSettings(BaseSettings):
    # Kill switch: off = every WhatsApp step is skipped (recorded as skipped, nothing sent).
    crm_whatsapp_enabled: bool = True
    # Optional JSON overrides of the catalog (domain/whatsapp_catalog.py), message key ->
    # {"name": "<template name>", "language": "ar"}, e.g. {"lead_welcome": {"name": "welcome_v2"}}.
    crm_whatsapp_templates: str = "{}"
    # Custom templates written from the dashboard / MCP (whatsapp.template_save), message key ->
    # {"category": "MARKETING", "body": "هلا {{1}} …", "params": ["first_name"]}. Submitted to Meta
    # like the catalog drafts; usable in flows once approved (domain/whatsapp_catalog.py).
    crm_whatsapp_custom_templates: str = "{}"
    # Path after the booking site for template URL buttons (https://emastryacademy.bitrix24.site/{{1}})
    # when the lead has no personal booking link on that site.
    crm_whatsapp_booking_path: str | None = None
    # Reply polling: contacts we messaged are watched this long; checked every N seconds.
    crm_whatsapp_poll_seconds: int = Field(default=300, ge=60)
    crm_whatsapp_watch_days: int = Field(default=14, ge=1)
    # Customer emails go out from the responsible rep's mailbox connected in Bitrix (CRM email);
    # if that fails (no mailbox / not allowed) they fall back to CRM_EMAIL_FROM via Resend.
    crm_email_via_bitrix: bool = True
    crm_email_from: str | None = None
    crm_email_from_name: str = "ماستري أكاديمي للأعمال"
    crm_email_reply_to: str | None = None
    # Outside production only these emails/phones (comma list) receive customer messages.
    crm_test_recipients: str = ""
    # Customer email provider: sendpulse (SMTP API) | bitrix (rep mailbox, Resend fallback) | resend.
    crm_email_provider: str = "sendpulse"
    # Public image (JPG/PNG) for the "appointment confirmed" WhatsApp card header.
    crm_whatsapp_booked_image_url: str | None = None
    # Public folder with the Sales Academy email images (logo, expert photo, icons, dashboards);
    # served by the B2B landing (b2b_sales_academy/demo1/public/email). Empty = emails without images.
    crm_email_assets_base_url: str = "https://business.sales.emasteryacademy.com/email"
    # Contact line in the email footer.
    crm_email_contact: str = "business@emasteryacademy.com"
    # Ordered email providers; the first that accepts the message wins (sendpulse, resend, crm).
    # "crm" = the responsible rep's mailbox through the CRM provider (Bitrix email activity).
    email_providers: str = "sendpulse,resend"
    # Central sender used by Resend (and as the SendPulse From when no rep mailbox is used).
    resend_access_key: str | None = Field(default=None, validation_alias="RESEND_ACCESS_KEY")
    notifications_enabled: bool = Field(default=True, validation_alias="NOTIFICATIONS_ENABLED")
    notifications_from_email: str = "notifications@masteryacademy.site"
    notifications_from_name: str = "Mastery Academy"
    notifications_reply_to: str | None = None
    notifications_base_url: str = "https://business.sales.emasteryacademy.com"
    notifications_logo_url: str = "https://masteryacademy.site/assets/logos/ma-logo-ink.svg"
    support_from_email: str = "support@masteryacademy.site"
    invoice_website: str = "masteryacademy.site"
