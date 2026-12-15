"""Sales campaign fixes (2026-12-15): email cleanup, meeting-link fallback, WhatsApp send timeouts."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from temporalio.exceptions import ApplicationError

from app.core.email_address import clean_email, email_issue
from app.modules.integrations.domain.models import CrmRecord, EntityKind, EntityRef
from app.modules.integrations.infrastructure.sendpulse.client import SendPulseError
from app.modules.marketing.presentation.schemas import VisitorIn
from app.modules.sales.presentation.schemas import LeadIntakeIn
from app.modules.sales.workflows import activities
from app.modules.sales.workflows.activities import (
    _meeting_link,
    _Target,
    outbound_since,
    rep_meeting_links,
)

pytestmark = pytest.mark.anyio


# --------------------------------------------------------------------------- email cleanup


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("\u200fsara@x.co\u200e", "sara@x.co"),  # RTL marks pasted from an Arabic keyboard
        ("  Sara@X.CO ", "Sara@x.co"),  # domain lower-cased, local part kept
        ("sara١@x.co", "sara1@x.co"),  # Arabic-Indic digit
        ("ｓａｒａ@x.co", "sara@x.co"),  # full-width letters
        ("<sara@x.co>", "sara@x.co"),
        ("sara@x .co", "sara@x.co"),
        ("sara@x\u00a0.co", "sara@x.co"),
        ("sara@مثال.com", "sara@xn--mgbh0fb.com"),  # IDN domain -> punycode
    ],
)
def test_clean_email_repairs_pasted_addresses(raw: str, clean: str) -> None:
    assert clean_email(raw) == clean


@pytest.mark.parametrize("raw", ["ساره@x.co", "sara@@x.co", "sara", "sara@x", "", None, "a" * 250 + "@x.co"])
def test_clean_email_refuses_unusable_addresses(raw: str | None) -> None:
    assert clean_email(raw) is None


def test_email_issue_names_the_reason() -> None:
    assert email_issue(None) == "no_customer_email"
    assert email_issue("  ") == "no_customer_email"
    assert email_issue("ساره@x.co") == "invalid_customer_email"
    assert email_issue("\u200fsara@x.co") is None


def _intake(**over: object) -> dict:
    return {
        "company": "النخبة", "fullName": "سارة أحمد", "phone": "+966501234567", "email": "sara@x.co",
        "employees": "11-30", "salesEmployees": 5, "country": "SA", "countryName": "Saudi Arabia", **over,
    }


def test_booking_form_stores_the_cleaned_email() -> None:
    lead = LeadIntakeIn.model_validate(_intake(email="\u200fSara@X.co", inviteEmail="ساره@x.co"))
    assert lead.email == "Sara@x.co"
    assert lead.invite_email is None  # an unusable invite is dropped, the booking still goes through


def test_booking_form_rejects_an_arabic_email() -> None:
    with pytest.raises(ValidationError):
        LeadIntakeIn.model_validate(_intake(email="ساره@x.co"))


def test_visitor_box_cleans_and_rejects() -> None:
    assert VisitorIn.model_validate({"email": "sara@x .co"}).email == "sara@x.co"
    with pytest.raises(ValidationError):
        VisitorIn.model_validate({"email": "ساره@x.co"})


def test_target_without_a_usable_email_skips_with_the_reason() -> None:
    target = _target(customer_email=None, email_issue="invalid_customer_email")
    assert str(target.no_email()) == "invalid_customer_email"
    assert str(_target(customer_email=None).no_email()) == "no_customer_email"


# --------------------------------------------------------------------------- meeting link


def _target(link: str | None = None, assigned: int | None = 14, **over: object) -> _Target:
    record = CrmRecord(ref=EntityRef(EntityKind.LEAD, "3386"), custom={"meeting_link": link} if link else {})
    fields = {
        "entity": "lead", "bitrix_id": 3386, "record": record, "lead_row": None, "customer_email": "sara@x.co",
        "customer_phone": "+966501234567", "customer_name": "سارة", "company": "النخبة",
        "assigned_user_id": assigned, **over,
    }
    return _Target(**fields)


def _links(rooms: str = "", default: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(crm_rep_meeting_links=rooms, crm_default_meeting_link=default)


ROOMS = '{"14": "https://meet.google.com/rep-fourteen", "15": "http://insecure", "16": 7}'


def test_rep_meeting_links_keeps_only_https_links() -> None:
    assert rep_meeting_links(ROOMS) == {"14": "https://meet.google.com/rep-fourteen"}
    assert rep_meeting_links("not json") == {}
    assert rep_meeting_links("[1]") == {}
    assert rep_meeting_links(None) == {}


def test_meeting_link_prefers_the_record_then_rep_room_then_team_room() -> None:
    team = "https://meet.google.com/team-room"
    assert _meeting_link(_target("https://zoom.us/j/1"), _links(ROOMS, team)) == "https://zoom.us/j/1"
    assert _meeting_link(_target(), _links(ROOMS, team)) == "https://meet.google.com/rep-fourteen"
    assert _meeting_link(_target(assigned=99), _links(ROOMS, team)) == team
    assert _meeting_link(_target(assigned=None), _links(ROOMS, team)) == team


def test_meeting_link_missing_everywhere_is_none() -> None:
    assert _meeting_link(_target("not a link"), _links()) is None
    assert _meeting_link(_target(), _links(default="http://insecure")) is None


# --------------------------------------------------------------------------- WhatsApp timeout


STARTED = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)


def _msg(direction: int, at: datetime, template: str | None = "sa_welcome", **extra: object) -> dict:
    data = {"template": {"name": template}} if template else {}
    return {"id": f"m{at.second}", "direction": direction, "created_at": at.isoformat(), "data": data, **extra}


def test_outbound_since_finds_only_our_new_bot_message() -> None:
    old = _msg(2, STARTED - timedelta(minutes=5))
    inbound = _msg(1, STARTED + timedelta(seconds=2))
    other = _msg(2, STARTED + timedelta(seconds=1), template="sa_other")
    ours = _msg(2, STARTED + timedelta(seconds=3))
    assert outbound_since([old, inbound, other], STARTED, "sa_welcome") is None
    assert outbound_since([old, inbound, other, ours], STARTED, "sa_welcome") is ours
    no_name = _msg(2, STARTED + timedelta(seconds=1), template=None)
    assert outbound_since([no_name], STARTED, "sa_welcome") is no_name


class FakeSendPulse:
    def __init__(self, *, recent=None, contact=True, check_fails=False, resend_fails=False):
        self.recent = recent or []
        self.contact = contact
        self.check_fails = check_fails
        self.resend_fails = resend_fails
        self.sent: list[str] = []

    async def contact_by_phone(self, phone):
        if self.check_fails:
            raise SendPulseError("/whatsapp/contacts/getByPhone", "NETWORK", "ReadTimeout")
        return {"id": "c1"} if self.contact else None

    async def messages(self, contact_id, *, size=20):
        return self.recent

    async def send_template(self, *, phone, name, language, components):
        self.sent.append(name)
        if self.resend_fails:
            raise SendPulseError("/whatsapp/contacts/sendTemplateByPhone", "NETWORK", "ReadTimeout")
        return {"id": "new", "contact_id": "c1"}


ENTRY = SimpleNamespace(name="sa_welcome", language="ar")
TIMEOUT = SendPulseError("/whatsapp/contacts/sendTemplateByPhone", "NETWORK", "ReadTimeout")


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(activities, "WHATSAPP_CONFIRM_DELAY_SECONDS", 0)


async def test_timeout_but_delivered_is_not_sent_again() -> None:
    client = FakeSendPulse(recent=[_msg(2, datetime.now(UTC))])
    started = datetime.now(UTC) - timedelta(seconds=1)
    message = await activities._confirm_or_resend(client, "966501234567", ENTRY, [], started, TIMEOUT)
    assert client.sent == [] and message["contact_id"] == "c1"


async def test_timeout_and_not_delivered_is_sent_once_more() -> None:
    client = FakeSendPulse(recent=[_msg(1, datetime.now(UTC))])
    message = await activities._confirm_or_resend(client, "966501234567", ENTRY, [], datetime.now(UTC), TIMEOUT)
    assert client.sent == ["sa_welcome"] and message["id"] == "new"


async def test_timeout_for_a_new_contact_is_sent_once_more() -> None:
    client = FakeSendPulse(contact=False)
    await activities._confirm_or_resend(client, "966501234567", ENTRY, [], datetime.now(UTC), TIMEOUT)
    assert client.sent == ["sa_welcome"]


async def test_timeout_that_cannot_be_checked_is_never_resent() -> None:
    client = FakeSendPulse(check_fails=True)
    with pytest.raises(ApplicationError) as err:
        await activities._confirm_or_resend(client, "966501234567", ENTRY, [], datetime.now(UTC), TIMEOUT)
    assert err.value.non_retryable and client.sent == []


async def test_failed_resend_is_a_final_failure() -> None:
    client = FakeSendPulse(resend_fails=True)
    with pytest.raises(ApplicationError) as err:
        await activities._confirm_or_resend(client, "966501234567", ENTRY, [], datetime.now(UTC), TIMEOUT)
    assert err.value.non_retryable and client.sent == ["sa_welcome"]
