"""The real stop rules of the editable journeys (``activities.crm_journey_gate``) over a fake CRM."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import get_settings
from app.modules.sales.workflows import activities as a
from tests.unit.sales.crm_fakes import record

pytestmark = pytest.mark.anyio
NOW = datetime.now(UTC).replace(second=0, microsecond=0)
MEETING = NOW + timedelta(days=2)


class Crm:
    def __init__(self) -> None:
        self.lead = {"ID": "7", "STATUS_ID": "UC_BOOKED", "EMAIL": [{"VALUE": "a@b.co"}]}
        self.deal: dict | None = None

    async def get(self, ref):
        raw = self.lead if ref.kind.value == "lead" else self.deal
        return record(ref.kind.value, raw, self.settings) if raw is not None else None


class Repo:
    contact: dict | None = None

    def __init__(self, session) -> None: ...

    async def stage_map(self, entity):
        if entity == "lead":
            return {"UC_BOOKED": "meeting", "UC_MISSED": "meeting_reschedule", "UC_DONE": "attended", "UC_NA1": "no_answer",
                    "UC_NURTURE": "nurture"}
        return {"QUOTE": "proposal", "NEGO": "negotiation", "WON": "won", "LOSE": "lost", "MEET": "meeting"}

    async def get_lead(self, lead_id):
        return {"lead_id": lead_id, "email": "a@b.co", "bitrix_lead_id": 7}

    async def get_whatsapp_contact(self, phone):
        return self.contact


@pytest.fixture
def crm(monkeypatch):
    fake = Crm()
    settings = get_settings().model_copy(update={"crm_enabled": True, "crm_lead_missed_status_ids": "UC_MISSED",
                                                  "crm_lead_meeting_field": "UF_CRM_MEET"})
    switch = {"enabled": True}

    @asynccontextmanager
    async def session():
        yield None

    async def live(key, _settings):
        return switch

    async def no(_email):
        return False

    async def last(_email):
        return fake.last_email

    fake.switch, fake.last_email, fake.settings = switch, None, settings
    monkeypatch.setattr(a, "_settings", lambda: settings)
    monkeypatch.setattr(a, "_crm", lambda: fake)
    monkeypatch.setattr(a, "crm_session", session)
    monkeypatch.setattr(a, "CrmRepository", Repo)
    monkeypatch.setattr(a, "live_journey", live)
    monkeypatch.setattr(a, "_unsubscribed", no)
    monkeypatch.setattr(a, "last_marketing_email_at", last)
    return fake


def book(crm: Crm, when: datetime | None) -> None:
    crm.lead[crm.settings.crm_lead_meeting_field] = when.isoformat() if when else ""


async def gate(journey: str, **cmd):
    return await a.crm_journey_gate({
        "journey": journey, "sequence": journey, "followup": True, "started_at": NOW.isoformat(), "row": "x",
        "lead_id": "L", "bitrix_lead_id": 7, "entity": "lead", "channel": "email", **cmd})


async def test_reminders_follow_their_own_meeting(crm) -> None:
    meeting = {"meeting_at": MEETING.isoformat(), "status": "UC_BOOKED"}
    book(crm, MEETING)
    assert await gate("meeting", **meeting) == {}
    crm.lead["STATUS_ID"] = "UC_MISSED"
    assert await gate("meeting", **meeting) == {"stop": "missed"}
    # Rebooked while the status still said "missed": the new meeting keeps its reminders.
    assert await gate("meeting", **{**meeting, "status": "UC_MISSED"}) == {}
    crm.lead["STATUS_ID"] = "UC_BOOKED"
    book(crm, MEETING + timedelta(hours=1))
    assert await gate("meeting", **meeting) == {"stop": "meeting_changed"}
    book(crm, None)
    assert await gate("meeting", **meeting) == {"stop": "meeting_changed"}


async def test_switching_a_journey_off_stops_running_customers(crm) -> None:
    crm.switch["enabled"] = False
    assert await gate("won", sequence="won") == {"stop": "journey_off"}


async def test_thank_you_is_not_sent_once_corrected_to_missed(crm) -> None:
    crm.lead["STATUS_ID"] = "UC_DONE"
    assert await gate("attended", followup=False) == {}
    crm.lead["STATUS_ID"] = "UC_MISSED"
    assert await gate("attended", followup=False) == {"stop": "missed"}


async def test_no_answer_stops_when_the_rep_moves_the_lead(crm) -> None:
    crm.lead["STATUS_ID"] = "UC_NA1"
    assert await gate("no_answer", status="UC_NA1") == {}
    crm.lead["STATUS_ID"] = "UC_BOOKED"
    assert await gate("no_answer", status="UC_NA1") == {"stop": "status_changed"}


async def test_nurture_after_a_quiet_quote_is_not_stopped_by_the_converted_lead(crm) -> None:
    crm.lead["STATUS_ID"] = "CONVERTED"
    crm.deal = {"ID": "9", "STAGE_ID": "QUOTE"}
    assert await gate("nurture", deal_id=9, origin="quote") == {}
    crm.deal["STAGE_ID"] = "WON"
    assert await gate("nurture", deal_id=9, origin="quote") == {"stop": "deal:won"}
    assert await gate("nurture") == {"stop": "stage:converted"}  # any other origin: back in sales


async def test_nurture_shares_the_one_marketing_email_a_day(crm) -> None:
    crm.lead["STATUS_ID"] = "UC_NURTURE"
    crm.last_email = datetime.now(UTC)
    held = await gate("nurture", capped=True)
    assert datetime.fromisoformat(held["wait_until"]) > NOW
    crm.last_email = NOW - timedelta(days=2)
    assert await gate("nurture", capped=True) == {}


async def test_our_own_first_whatsapp_is_not_a_reply(crm, monkeypatch) -> None:
    """The contact row starts with our send time as its "seen until" mark; only a counted reply stops."""
    crm.lead["PHONE"] = [{"VALUE": "+966500000001"}]
    sent = NOW + timedelta(minutes=1)
    monkeypatch.setattr(Repo, "contact", {"last_inbound_seen_at": sent, "last_outbound_at": NOW - timedelta(days=2), "replies": 0})
    assert await gate("registered", sequence="no_booking") == {}
    monkeypatch.setattr(Repo, "contact", {"last_inbound_seen_at": sent, "replies": 1})
    assert await gate("registered", sequence="no_booking") == {"stop": "replied_whatsapp"}
    monkeypatch.setattr(Repo, "contact", {"last_inbound_seen_at": NOW - timedelta(days=9), "replies": 3})  # before this journey
    assert await gate("registered", sequence="no_booking") == {}
