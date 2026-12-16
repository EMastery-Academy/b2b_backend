"""Picks the adapter behind each port from settings. Business modules call these factories and
never import a vendor package.

- ``CRM_PROVIDER``: ``bitrix`` (live REST, webhook + fallback proxy) | ``simulator`` (in-DB
  Bitrix simulator, refused in production) | ``frappe`` (stub, answers 503). The B2C setting
  ``CRM_BITRIX_MODE=simulate`` still selects the simulator.
- ``MARKETING_PROVIDER``: ``activecampaign`` | ``none``.
- ``WHATSAPP_PROVIDER``: ``sendpulse`` | ``none``.
- ``MEETING_PROVIDER``: ``google`` | ``simulator`` (refused in production).
- ``EMAIL_PROVIDERS``: ordered failover list, e.g. ``sendpulse,resend``.
"""

from __future__ import annotations

from app.core.config import Settings, get_settings
from app.core.errors import IntegrationUnavailableError
from app.modules.integrations.application.ports import (
    CrmProvider,
    EmailSender,
    MarketingPlatform,
    MeetingCalendar,
    WhatsAppSender,
)

CRM_PROVIDERS = ("bitrix", "simulator", "frappe")


def crm_provider_name(settings: Settings) -> str:
    name = (settings.crm_provider or "bitrix").strip().lower()
    if name == "bitrix" and (settings.crm_bitrix_mode or "live").strip().lower() == "simulate":
        return "simulator"
    return name


def crm_ready(settings: Settings) -> bool:
    """The selected CRM can be called (credentials present). False for the Frappe stub."""
    name = crm_provider_name(settings)
    if name == "simulator":
        return settings.environment.lower() not in {"production", "prod"}
    if name == "bitrix":
        from app.modules.integrations.infrastructure.bitrix.adapter import bitrix_endpoints

        return bool(bitrix_endpoints(settings))
    return False


def get_crm_provider(settings: Settings | None = None, *, dialect=None) -> CrmProvider:  # noqa: ANN001
    """``dialect`` overrides the raw Bitrix adapter (tests inject a ``SimulatedBitrixAdapter``)."""
    resolved = settings or get_settings()
    name = crm_provider_name(resolved)
    if name in {"bitrix", "simulator"}:
        from app.modules.integrations.infrastructure.bitrix.provider import (
            DEAL_FIELD_SETTINGS,
            BitrixCrmProvider,
            field_map_from_settings,
            known_users_from_settings,
        )

        if dialect is None:
            if name == "simulator":
                if resolved.environment.lower() in {"production", "prod"}:
                    raise IntegrationUnavailableError("the CRM simulator is not allowed in production")
                from app.modules.integrations.infrastructure.bitrix.simulator import SimulatedBitrixAdapter

                dialect = SimulatedBitrixAdapter()
            else:
                from app.modules.integrations.infrastructure.bitrix.adapter import get_crm_adapter

                dialect = get_crm_adapter(resolved)
        return BitrixCrmProvider(
            dialect,
            field_map=field_map_from_settings(resolved),
            deal_field_map=field_map_from_settings(resolved, DEAL_FIELD_SETTINGS),
            outbound_token=resolved.bitrix24_outbound_token,
            domain=resolved.bitrix24_domain,
            known_users=known_users_from_settings(resolved),
            name=name,
        )
    if name == "frappe":
        from app.modules.integrations.infrastructure.frappe.provider import FrappeCrmProvider

        return FrappeCrmProvider(  # type: ignore[return-value]
            url=resolved.frappe_crm_url, api_key=resolved.frappe_crm_api_key, api_secret=resolved.frappe_crm_api_secret
        )
    raise IntegrationUnavailableError(f"unknown CRM_PROVIDER {name!r} (expected one of {', '.join(CRM_PROVIDERS)})")


def get_marketing_platform(settings: Settings | None = None) -> MarketingPlatform | None:
    """None when marketing sync is off (``MARKETING_PROVIDER=none``)."""
    resolved = settings or get_settings()
    name = (resolved.marketing_provider or "none").strip().lower()
    if name == "none":
        return None
    if name == "activecampaign":
        from app.modules.integrations.infrastructure.activecampaign.client import (
            ActiveCampaignNotConfigured,
            get_activecampaign_client,
        )
        from app.modules.integrations.infrastructure.activecampaign.platform import ActiveCampaignPlatform

        try:
            client = get_activecampaign_client(resolved)
        except ActiveCampaignNotConfigured as exc:
            raise IntegrationUnavailableError(str(exc)) from None
        return ActiveCampaignPlatform(
            client,
            list_id=resolved.activecampaign_b2b_list_id,
            account_id=resolved.activecampaign_b2b_account_id,
            event_key=resolved.activecampaign_b2b_event_key,
            webhook_token=resolved.activecampaign_b2b_webhook_token,
        )
    raise IntegrationUnavailableError(f"unknown MARKETING_PROVIDER {name!r}")


def get_meeting_calendar(settings: Settings | None = None) -> MeetingCalendar:
    """Raises ``IntegrationUnavailableError`` when it is switched off or not configured."""
    resolved = settings or get_settings()
    if not resolved.google_meet_enabled:
        raise IntegrationUnavailableError("Google Meet scheduling is switched off (GOOGLE_MEET_ENABLED)")
    name = (resolved.meeting_provider or "google").strip().lower()
    if name == "simulator":
        if resolved.environment.lower() in {"production", "prod"}:
            raise IntegrationUnavailableError("the meeting simulator is not allowed in production")
        from app.modules.integrations.infrastructure.bitrix.simulator import SqlSimStore
        from app.modules.integrations.infrastructure.google.simulator import StoredMeetingCalendar

        return StoredMeetingCalendar(SqlSimStore(), redirect_uri=google_redirect_uri(resolved))
    if name == "google":
        if not (resolved.google_client_id and resolved.google_client_secret):
            raise IntegrationUnavailableError("Google Meet is not configured (GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET)")
        from app.modules.integrations.infrastructure.google.calendar import GoogleMeetCalendar

        return GoogleMeetCalendar(
            client_id=resolved.google_client_id,
            client_secret=resolved.google_client_secret,
            redirect_uri=google_redirect_uri(resolved),
            workspace_domain=resolved.google_workspace_domain,
            timeout=resolved.google_timeout_seconds,
        )
    raise IntegrationUnavailableError(f"unknown MEETING_PROVIDER {name!r}")


def google_redirect_uri(settings: Settings) -> str:
    """Must be listed under "Authorized redirect URIs" of the Google OAuth client."""
    return f"{settings.api_public_base_url.rstrip('/')}/api/v1/integrations/google/oauth/callback"


def get_whatsapp_sender(settings: Settings | None = None) -> WhatsAppSender | None:
    resolved = settings or get_settings()
    name = (resolved.whatsapp_provider or "none").strip().lower()
    if name == "none":
        return None
    if name == "sendpulse":
        from app.modules.integrations.infrastructure.sendpulse.client import SendPulseNotConfigured, get_sendpulse_client
        from app.modules.integrations.infrastructure.sendpulse.whatsapp import SendPulseWhatsApp

        try:
            return SendPulseWhatsApp(get_sendpulse_client(resolved))
        except SendPulseNotConfigured as exc:
            raise IntegrationUnavailableError(str(exc)) from None
    raise IntegrationUnavailableError(f"unknown WHATSAPP_PROVIDER {name!r}")


def get_email_senders(settings: Settings | None = None) -> list[EmailSender]:
    """Configured senders in failover order; unconfigured ones are left out."""
    resolved = settings or get_settings()
    senders: list[EmailSender] = []
    for name in (part.strip().lower() for part in (resolved.email_providers or "").split(",")):
        if name == "sendpulse":
            from app.modules.integrations.infrastructure.sendpulse.client import (
                SendPulseNotConfigured,
                get_sendpulse_client,
            )
            from app.modules.integrations.infrastructure.sendpulse.email import SendPulseEmailSender

            try:
                client = get_sendpulse_client(resolved)
            except SendPulseNotConfigured:
                continue
            senders.append(
                SendPulseEmailSender(
                    client,
                    from_email=resolved.crm_email_from or resolved.notifications_from_email,
                    from_name=resolved.crm_email_from_name,
                    reply_to=resolved.crm_email_reply_to,
                )
            )
        elif name == "resend":
            if not (resolved.resend_access_key or "").strip():
                continue
            from app.modules.integrations.infrastructure.resend.sender import ResendSender

            senders.append(ResendSender(resolved))
        elif name:
            raise IntegrationUnavailableError(f"unknown email provider {name!r} in EMAIL_PROVIDERS")
    return senders
