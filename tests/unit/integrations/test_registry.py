from __future__ import annotations

import pytest

from app.core.config import get_settings
from app.core.errors import IntegrationUnavailableError
from app.modules.integrations.application.ports import CrmProvider
from app.modules.integrations.domain.models import EntityKind
from app.modules.integrations.infrastructure import registry
from app.modules.integrations.infrastructure.bitrix.provider import BitrixCrmProvider
from app.modules.integrations.infrastructure.bitrix.simulator import MemorySimStore, SimulatedBitrixAdapter
from app.modules.integrations.infrastructure.frappe.provider import FrappeCrmProvider


def _settings(**overrides):
    return get_settings().model_copy(update=overrides)


def test_crm_provider_names() -> None:
    assert registry.crm_provider_name(_settings(crm_provider="bitrix", crm_bitrix_mode="live")) == "bitrix"
    assert registry.crm_provider_name(_settings(crm_provider="bitrix", crm_bitrix_mode="simulate")) == "simulator"
    assert registry.crm_provider_name(_settings(crm_provider=" Frappe ")) == "frappe"


def test_simulator_provider_maps_fields_from_settings() -> None:
    settings = _settings(crm_provider="simulator", crm_tags_field="UF_CRM_SA_TAGS", crm_meeting_field=None)
    provider = registry.get_crm_provider(settings, dialect=SimulatedBitrixAdapter(MemorySimStore()))
    assert isinstance(provider, BitrixCrmProvider) and isinstance(provider, CrmProvider)
    assert provider.name == "simulator"
    assert provider._field_code(EntityKind.LEAD, "tags") == provider._field_code(EntityKind.DEAL, "tags") == "UF_CRM_SA_TAGS"


def test_the_meeting_link_has_its_own_field_on_deals() -> None:
    def codes(**overrides):
        settings = _settings(crm_provider="simulator", crm_meeting_link_field="UF_CRM_LEAD_LINK", **overrides)
        provider = registry.get_crm_provider(settings, dialect=SimulatedBitrixAdapter(MemorySimStore()))
        return [provider._field_code(kind, "meeting_link") for kind in (EntityKind.LEAD, EntityKind.DEAL)]

    assert codes() == ["UF_CRM_LEAD_LINK", "UF_CRM_69DD1D3469819"]
    assert codes(crm_deal_meeting_link_field="") == ["UF_CRM_LEAD_LINK", "UF_CRM_LEAD_LINK"]


def test_simulator_refused_in_production() -> None:
    with pytest.raises(IntegrationUnavailableError):
        registry.get_crm_provider(_settings(crm_provider="simulator", environment="production"))


def test_live_bitrix_provider_builds_without_network() -> None:
    provider = registry.get_crm_provider(_settings(crm_provider="bitrix", crm_bitrix_mode="live",
                                                   bitrix24_webhook_url="https://portal.test/rest/1/x/"))
    assert provider.name == "bitrix" and provider.health()[0].available


@pytest.mark.anyio
async def test_frappe_is_a_503_stub() -> None:
    provider = registry.get_crm_provider(_settings(crm_provider="frappe"))
    assert isinstance(provider, FrappeCrmProvider) and not provider.health()[0].available
    with pytest.raises(IntegrationUnavailableError):
        await provider.create_lead(None)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_unknown_crm_provider() -> None:
    with pytest.raises(IntegrationUnavailableError):
        registry.get_crm_provider(_settings(crm_provider="salesforce"))


def test_marketing_none_and_unconfigured() -> None:
    assert registry.get_marketing_platform(_settings(marketing_provider="none")) is None
    with pytest.raises(IntegrationUnavailableError):
        registry.get_marketing_platform(_settings(marketing_provider="activecampaign", activecampaign_b2b_url=None))


def test_whatsapp_none_and_unconfigured() -> None:
    assert registry.get_whatsapp_sender(_settings(whatsapp_provider="none")) is None
    with pytest.raises(IntegrationUnavailableError):
        registry.get_whatsapp_sender(_settings(whatsapp_provider="sendpulse", send_pulse_api_key=None))


def test_email_senders_keep_order_and_skip_unconfigured() -> None:
    both = _settings(email_providers="resend,sendpulse", resend_access_key="re_x", send_pulse_api_key="k",
                     crm_sendpulse_bot_id="bot", crm_email_from=None)
    assert [s.name for s in registry.get_email_senders(both)] == ["resend", "sendpulse"]
    only_resend = _settings(email_providers="sendpulse,resend", resend_access_key="re_x", send_pulse_api_key=None)
    assert [s.name for s in registry.get_email_senders(only_resend)] == ["resend"]
    with pytest.raises(IntegrationUnavailableError):
        registry.get_email_senders(_settings(email_providers="mailgun"))
