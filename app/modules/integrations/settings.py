"""External service credentials and provider selection.

Business modules never read these: they ask the provider registry for a port."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings


class IntegrationsSettings(BaseSettings):
    # Which adapter serves each capability (app/modules/integrations/infrastructure/registry.py).
    # crm: bitrix | simulator | frappe; marketing: activecampaign | none; whatsapp: sendpulse | none.
    crm_provider: str = "bitrix"
    marketing_provider: str = "activecampaign"
    whatsapp_provider: str = "sendpulse"
    # Inbound webhook (REST credential): https://<portal>/rest/<user>/<secret>/
    bitrix24_webhook_url: str | None = Field(default=None, validation_alias="BITRIX24_WEBHOOK_URL")
    # application_token of the outbound webhook; authenticates Bitrix -> backend events.
    bitrix24_outbound_token: str | None = Field(default=None, validation_alias="BITRIX24_OUTBOUND_TOKEN")
    # Fallback REST endpoint used when the webhook refuses (e.g. FEATURE_NOT_AVAILABLE_ON_CURRENT_PLAN):
    # the support team's Bitrix24 app proxy (https://…/b24app/rest/<token>/), same REST dialect.
    bitrix24_fallback_webhook_url: str | None = Field(default=None, validation_alias="BITRIX24_FALLBACK_WEBHOOK_URL")
    bitrix24_failover_cooldown_seconds: float = Field(default=300.0, ge=0)
    # Bitrix users when user.get is not allowed (the app proxy has the crm scope only):
    # {"14": {"NAME": "Ebrahim", "LAST_NAME": "", "EMAIL": "ebrahim@emasteryacademy.com"}}.
    crm_users: str = (
        '{"14": {"NAME": "Ebrahim", "LAST_NAME": "", "EMAIL": "ebrahim@emasteryacademy.com"},'
        ' "16": {"NAME": "حسام أنور", "LAST_NAME": "", "EMAIL": "hossam.anwar@emasteryacademy.com"}}'
    )
    bitrix24_domain: str = "crm.emasteryacademy.com"
    bitrix24_timeout_seconds: float = Field(default=20.0, gt=0)
    bitrix24_requests_per_second: float = Field(default=2.0, gt=0)
    send_pulse_api_key: str | None = Field(default=None, validation_alias="SEND_PULSE_API_KEY")
    crm_sendpulse_bot_id: str | None = "6a871cededd881baba0c51e2"  # Mastery Academy Business
    # Account API URL (Settings -> Developer), e.g. https://<account>.api-us1.com
    activecampaign_b2b_url: str | None = Field(default=None, validation_alias="ACTIVECAMPAIGN_B2B_URL")
    activecampaign_b2b_key: str | None = Field(default=None, validation_alias="ACTIVECAMPAIGN_B2B_KEY")
    # Google Meet: staff-scheduled meetings on the host's own Google Calendar
    # (sales/application/meetings.py). On by default; false is a kill switch. Without the OAuth client
    # below nothing is connected and the journeys use the meeting link typed in the CRM, as before.
    # provider: google | simulator (local only, refused in production).
    google_meet_enabled: bool = True
    meeting_provider: str = "google"
    google_client_id: str | None = Field(default=None, validation_alias="GOOGLE_CLIENT_ID")
    google_client_secret: str | None = Field(default=None, validation_alias="GOOGLE_CLIENT_SECRET")
    # Fernet key that encrypts the hosts' refresh tokens; several keys, comma separated, to rotate.
    google_token_key: str | None = Field(default=None, validation_alias="GOOGLE_TOKEN_KEY")
    # Only accounts of this Google Workspace domain may be connected as hosts. Empty = any.
    google_workspace_domain: str = "emasteryacademy.com"
    google_timeout_seconds: float = Field(default=15.0, gt=0)
    # Frappe CRM (adapter not implemented yet; selecting it answers 503).
    frappe_crm_url: str | None = None
    frappe_crm_api_key: str | None = None
    frappe_crm_api_secret: str | None = None
