import json
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from pydantic import ValidationError

from app.modules.sales.application.services import (
    InvalidBitrixEvent,
    UnauthorizedBitrixEvent,
    parse_bitrix_event,
    verify_bitrix_event,
)
from app.modules.sales.infrastructure.emails import MESSAGES, SalesEmailContext, build_sales_email
from app.modules.sales.presentation.schemas import LeadIntakeIn

SETTINGS = SimpleNamespace(bitrix24_outbound_token="tok-123", bitrix24_domain="crm.emasteryacademy.com")


def _form(event: str = "ONCRMLEADADD", entity_id: str = "1000983", token: str = "tok-123") -> bytes:
    return urlencode(
        {
            "event": event,
            "data[FIELDS][ID]": entity_id,
            "ts": "1764500000",
            "auth[domain]": "crm.emasteryacademy.com",
            "auth[application_token]": token,
        }
    ).encode()


def test_parses_form_encoded_event_and_strips_auth() -> None:
    event = parse_bitrix_event(_form(), "application/x-www-form-urlencoded")
    assert (event.event, event.entity_type, event.entity_id) == ("ONCRMLEADADD", "lead", 1000983)
    assert not any(key.startswith("auth") for key in event.raw)
    verify_bitrix_event(event, SETTINGS)


def test_parses_json_event() -> None:
    body = json.dumps(
        {
            "event": "ONCRMDEALUPDATE",
            "data": {"FIELDS": {"ID": "77"}},
            "ts": "1",
            "auth": {"domain": "crm.emasteryacademy.com", "application_token": "tok-123"},
        }
    ).encode()
    event = parse_bitrix_event(body, "application/json")
    assert (event.entity_type, event.entity_id) == ("deal", 77)
    assert "auth" not in event.raw


def test_dedupe_key_is_stable_per_event_and_timestamp() -> None:
    a = parse_bitrix_event(_form(), "application/x-www-form-urlencoded")
    b = parse_bitrix_event(_form(), "application/x-www-form-urlencoded")
    assert a.dedupe_key == b.dedupe_key


def test_rejects_wrong_token_and_foreign_portal() -> None:
    with pytest.raises(UnauthorizedBitrixEvent):
        verify_bitrix_event(parse_bitrix_event(_form(token="nope"), ""), SETTINGS)
    with pytest.raises(UnauthorizedBitrixEvent):
        verify_bitrix_event(
            parse_bitrix_event(_form(), ""), SimpleNamespace(bitrix24_outbound_token="tok-123", bitrix24_domain="other.bitrix24.com")
        )
    with pytest.raises(UnauthorizedBitrixEvent):
        verify_bitrix_event(parse_bitrix_event(_form(), ""), SimpleNamespace(bitrix24_outbound_token=None, bitrix24_domain=""))


def test_rejects_unsupported_events_and_missing_ids() -> None:
    with pytest.raises(InvalidBitrixEvent):
        parse_bitrix_event(_form(event="ONTASKADD"), "")
    with pytest.raises(InvalidBitrixEvent):
        parse_bitrix_event(_form(entity_id=""), "")


BOOKING = {
    "company": "  شركة   النخبة ",
    "fullName": "سارة أحمد",
    "phone": "00966 50 123 4567",
    "email": "sara@elite.sa",
    "employees": "31-50",
    "salesEmployees": 12,
    "country": "SA",
    "countryName": "Saudi Arabia",
    "website": "elite.sa",
    "source": "direct_form",
    "attribution": {"utm_source": "linkedin", "utm_campaign": "q1", "unknown": "x"},
}


def test_intake_normalises_like_the_landing_form() -> None:
    lead = LeadIntakeIn.model_validate(BOOKING).to_domain()
    assert lead.company == "شركة النخبة"
    assert lead.phone == "+966501234567"
    assert lead.website == "https://elite.sa"
    assert lead.source == "direct_form"
    assert lead.attribution.utm_source == "linkedin"


@pytest.mark.parametrize(
    "patch",
    [
        {"fullName": "سارة"},
        {"phone": "0501234567"},
        {"email": "not-an-email"},
        {"employees": "7-9"},
        {"employees": "11-30", "salesEmployees": 31},
        {"country": "Saudi"},
    ],
)
def test_intake_rejects_what_the_form_rejects(patch: dict) -> None:
    with pytest.raises(ValidationError):
        LeadIntakeIn.model_validate({**BOOKING, **patch})


@pytest.mark.parametrize("key", sorted(MESSAGES))
def test_every_sales_email_renders_in_the_b2c_layout(key: str) -> None:
    settings = SimpleNamespace(
        support_from_email="support@masteryacademy.site",
        notifications_logo_url="https://x/logo.svg",
        notifications_base_url="https://masteryacademy.site",
        invoice_website="masteryacademy.site",
        crm_email_reply_to=None,
        notifications_reply_to=None,
        crm_email_from=None,
        notifications_from_email="notifications@masteryacademy.site",
        crm_email_from_name="Mastery Academy · فريق المبيعات",
    )
    ctx = SalesEmailContext(
        recipient_name="سارة",
        company="شركة النخبة",
        rep_name="إبراهيم",
        rep_email="rep@example.com",
        meeting_at="2026-12-06 10:00",
        proposal_url="https://example.com/p.pdf",
        crm_url="https://crm.example.com/crm/lead/details/1/",
        extra={"when": "غدًا"},
    )
    email = build_sales_email(settings, key, to_email="sara@elite.sa", ctx=ctx)
    # Matrix emails (Sales Academy design) greet with «هلا» and the name highlighted
    # (automation_scripts.docx.md); the classic layout keeps «مرحبًا».
    salutation = "هلا <span" in email.html and ">سارة</span>" in email.html
    assert 'dir="rtl"' in email.html and ("مرحبًا سارة" in email.html or salutation)
    assert email.subject and email.text
    assert email.tags == [{"name": "category", "value": f"crm_{key}"}, {"name": "source", "value": "mastery-backend"}]
    if key.startswith("internal"):
        assert email.reply_to is None
    else:
        assert email.reply_to == "rep@example.com"
