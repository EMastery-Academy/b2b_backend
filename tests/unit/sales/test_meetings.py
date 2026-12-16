"""Staff-scheduled Google Meet meetings: hosts, scheduling, changes from both sides, notices."""

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet

from app.core.errors import IntegrationUnavailableError
from app.modules.integrations.application.ports import MeetingCalendar
from app.modules.integrations.domain.errors import CalendarAccessRevoked, CalendarError, CrmError
from app.modules.integrations.domain.models import CalendarAccount, MeetingDraft
from app.modules.integrations.infrastructure.google import calendar as google
from app.modules.integrations.infrastructure.google.simulator import SimulatedMeetingCalendar
from app.modules.integrations.infrastructure.registry import get_meeting_calendar
from app.modules.sales.application.meetings import MeetingError, MeetingInput, MeetingService, view
from app.modules.sales.infrastructure.meeting_repository import ActiveMeetingExists
from tests.unit.sales.crm_fakes import bitrix

pytestmark = pytest.mark.anyio
REP, EBRAHIM = 21, 14
KEY = Fernet.generate_key().decode()
LEAD_DATE, LEAD_LINK, DEAL_LINK = "UF_CRM_LEAD_MEETING", "UF_CRM_LINK", "UF_CRM_DEAL_LINK"


def _in(hours: float) -> datetime:
    return (datetime.now(UTC) + timedelta(hours=hours)).replace(second=0, microsecond=0)


class Meetings:
    """``MeetingRepository`` in memory, with its one-scheduled-row-per-record rule."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.hosts: dict[int, dict] = {}
        self.states: dict[str, dict] = {}

    async def insert(self, values):
        if await self.active(values["entity"], values["bitrix_id"]):
            raise ActiveMeetingExists
        self.rows[values["meeting_id"]] = {
            "google_event_id": None, "event_url": None, "meet_link": None, "status": "scheduled", "crm_synced": False,
            "last_error": None, "revision": 1, "created_at": datetime.now(UTC).replace(tzinfo=None),
            "updated_at": None, **values}

    async def get(self, meeting_id):
        row = self.rows.get(meeting_id)
        return dict(row) if row else None

    async def active(self, entity, bitrix_id):
        return next((dict(r) for r in self.rows.values() if (r["entity"], r["bitrix_id"], r["status"]) ==
                     (entity, int(bitrix_id), "scheduled")
                     and r["start_at"] + timedelta(minutes=r["duration_minutes"]) >= datetime.now(UTC)), None)

    async def update(self, meeting_id, *, revision=None, **values):
        row = self.rows[meeting_id]
        if revision is not None:
            if row["revision"] != revision:
                return False
            row["revision"] += 1
        row.update(values)
        return True

    async def made_link(self, link):
        return any(r["meet_link"] == link for r in self.rows.values())

    async def reassign(self, meeting_id, *, entity, bitrix_id):
        self.rows[meeting_id].update(entity=entity, bitrix_id=bitrix_id, crm_synced=False)

    async def upcoming(self, **_):
        return [dict(r) for r in self.rows.values() if r["status"] == "scheduled" and r["start_at"] > datetime.now(UTC)]

    async def cancelled_unsynced(self, **_):
        return [dict(r) for r in self.rows.values() if r["status"] == "cancelled" and not r["crm_synced"]]

    async def accounts(self):
        return [{"crm_user_id": key, **{k: v for k, v in row.items() if k != "refresh_token_enc"}}
                for key, row in self.hosts.items()]

    async def account(self, crm_user_id):
        row = self.hosts.get(crm_user_id)
        return {"crm_user_id": crm_user_id, **row} if row else None

    async def save_account(self, crm_user_id, *, email, token_enc, connected_by):
        self.hosts[crm_user_id] = {"google_email": email, "refresh_token_enc": token_enc, "status": "connected"}

    async def mark_reconnect(self, crm_user_id, error):
        self.hosts[crm_user_id]["status"] = "reconnect_needed"
        return True

    async def delete_account(self, crm_user_id):
        self.hosts.pop(crm_user_id)

    async def save_state(self, state_hash, *, crm_user_id, verifier, created_by, expires_at):
        self.states[state_hash] = {"crm_user_id": crm_user_id, "code_verifier": verifier, "created_by": created_by}

    async def take_state(self, state_hash):
        return self.states.pop(state_hash, None)


class Leads:
    """The few ``CrmRepository`` reads the service makes."""

    def __init__(self) -> None:
        self.steps: list[dict] = []
        self.row = {"lead_id": "L1", "bitrix_lead_id": 501, "bitrix_deal_id": 900, "company": "النخبة",
                    "full_name": "سارة", "email": "sara@elite.sa"}

    async def get_lead_by_bitrix(self, bitrix_id):
        return self.row if bitrix_id == 501 else None

    async def get_lead_by_deal(self, deal_id):
        return self.row if deal_id == 900 else None

    async def stage_map(self, entity):
        return {"NEW": "new", "UC_MEET": "meeting", "UC_POST": "meeting_reschedule"}

    async def list_stage_map(self):
        return [{"entity_type": "lead", "bitrix_stage_id": "UC_MEET", "semantic_key": "meeting", "sort_order": 50}]

    async def executions_for_lead(self, lead_id, deal_id):
        return []

    async def list_steps(self, workflow_ids):
        return [step for step in self.steps if step["workflow_id"] in workflow_ids]


class Portal:
    """Bitrix: one lead and the deal converted from it."""

    def __init__(self) -> None:
        self.lead = {"ID": "501", "TITLE": "النخبة", "NAME": "سارة", "STATUS_ID": "NEW", "ASSIGNED_BY_ID": str(REP),
                     "EMAIL": [{"VALUE": "sara@elite.sa"}], "ORIGINATOR_ID": "mastery-backend"}
        self.deal = {"ID": "900", "TITLE": "النخبة", "STAGE_ID": "NEW", "ASSIGNED_BY_ID": str(REP), "LEAD_ID": "501"}
        self.writes: list[dict] = []
        self.notes: list[str] = []
        self.down = False

    async def get_lead(self, lead_id):
        return dict(self.lead) if self.lead else None

    async def get_deal(self, deal_id):
        return dict(self.deal)

    async def update_lead(self, lead_id, fields):
        if self.down:
            raise CrmError("portal down")
        self.writes.append(fields)
        self.lead.update(fields)

    async def update_deal(self, deal_id, fields):
        self.writes.append(fields)
        self.deal.update(fields)

    async def get_user(self, user_id):
        return {"ID": str(user_id), "NAME": "Host", "EMAIL": f"host{user_id}@emasteryacademy.com"}

    async def add_comment(self, *, entity_type, entity_id, text):
        self.notes.append(text)
        return 1


class Starter:
    def __init__(self) -> None:
        self.woken: list[str] = []
        self.notices: list[dict] = []

    async def signal_lead_journey(self, lead_id):
        self.woken.append(lead_id)

    async def signal_deal_journey(self, deal_id):
        self.woken.append(f"deal:{deal_id}")

    async def start_meeting_notice(self, notice):
        self.notices.append(notice)


class World:
    def __init__(self) -> None:
        SimulatedMeetingCalendar.reset()
        self.settings = SimpleNamespace(
            google_token_key=KEY, crm_meeting_fallback_host_id=EBRAHIM, crm_meeting_duration_minutes=30,
            crm_deal_category_id=None, environment="test", crm_test_recipients="sara@elite.sa",
            crm_lead_meeting_field=LEAD_DATE, crm_meeting_field=LEAD_DATE, crm_meeting_link_field=LEAD_LINK,
            crm_deal_meeting_link_field=DEAL_LINK, bitrix24_domain="crm.example.com")
        self.calendar = SimulatedMeetingCalendar()
        self.meetings, self.leads, self.portal, self.starter = Meetings(), Leads(), Portal(), Starter()
        self.crm = bitrix(self.portal, self.settings)
        self.service = MeetingService(self.meetings, self.leads, self.crm, self.calendar, self.starter, self.settings)

    async def connect(self, user_id: int) -> None:
        url = await self.service.connect_url(user_id, admin="admin@x.y")
        query = parse_qs(urlsplit(url).query)
        assert await self.service.finish_connect(state=query["state"][0], code=query["code"][0]) == user_id

    async def schedule(self, start: datetime, **extra) -> dict:
        return await self.service.schedule("lead", 501, MeetingInput(start=start, **extra), source="dashboard", actor="a")

    async def ensure(self, start: datetime, entity: str = "lead"):
        record = await self.service._record(entity, 501 if entity == "lead" else 900)
        return await self.service.ensure_for_record(record, start, entity=entity, lead_row=self.leads.row)

    def event(self, row: dict) -> MeetingDraft:
        return SimulatedMeetingCalendar.events[(f"host{row['host_user_id']}@emasteryacademy.com",
                                                self.meetings.rows[row["meeting_id"]]["google_event_id"])]


@pytest.fixture
def world() -> World:
    return World()


# ------------------------------------------------------------------ hosts


async def test_connecting_a_host_is_single_use_and_the_token_is_encrypted(world: World) -> None:
    url = await world.service.connect_url(REP, admin="a")
    query = parse_qs(urlsplit(url).query)
    assert query["state"][0] not in world.meetings.states  # only its hash is stored
    await world.service.finish_connect(state=query["state"][0], code=query["code"][0])
    stored = world.meetings.hosts[REP]["refresh_token_enc"]
    assert "sim-" not in stored and Fernet(KEY).decrypt(stored.encode()).decode().startswith("sim-")
    with pytest.raises(MeetingError, match="already used"):
        await world.service.finish_connect(state=query["state"][0], code=query["code"][0])
    await world.service.disconnect(REP)
    assert REP not in world.meetings.hosts and SimulatedMeetingCalendar.revoked


async def test_without_a_token_key_nobody_is_sent_to_google(world: World) -> None:
    world.settings.google_token_key = None
    with pytest.raises(IntegrationUnavailableError, match="GOOGLE_TOKEN_KEY"):
        await world.service.connect_url(REP, admin="a")


async def test_host_is_the_rep_else_the_fallback(world: World) -> None:
    with pytest.raises(MeetingError) as error:
        await world.schedule(_in(24))
    assert error.value.code == "host_not_connected"
    await world.connect(EBRAHIM)
    row = await world.schedule(_in(24))
    assert row["host_user_id"] == EBRAHIM
    await world.service.cancel(row["meeting_id"], notify=False)
    await world.connect(REP)
    assert (await world.schedule(_in(25)))["host_user_id"] == REP


# ------------------------------------------------------------------ from the dashboard


async def test_schedule_writes_the_event_then_the_crm_and_wakes_the_journey(world: World) -> None:
    await world.connect(REP)
    start = _in(48)
    row = await world.schedule(start, agenda="التعارف", guests=("cfo@elite.sa",))
    assert row["meet_link"].startswith("https://meet.google.com/") and row["crm_synced"] and "google_event_id" not in row
    event = world.event(row)
    assert event.guests == ("sara@elite.sa", "cfo@elite.sa") and event.description == "التعارف"
    (write,) = world.portal.writes  # date, link and status in one update: the journey never sees half of it
    assert datetime.fromisoformat(write[LEAD_DATE]) == start and write[LEAD_LINK] == row["meet_link"]
    assert write["STATUS_ID"] == "UC_MEET"
    assert world.starter.woken == ["L1"] and world.starter.notices == []  # the journey tells the customer
    with pytest.raises(MeetingError) as error:
        await world.schedule(_in(72))
    assert error.value.code == "meeting_exists"


async def test_busy_host_is_refused_unless_forced_and_past_times_always(world: World) -> None:
    await world.connect(REP)
    start = _in(48)
    other = MeetingDraft("e1", "x", start, 60)
    await world.calendar.create(CalendarAccount(f"host{REP}@emasteryacademy.com", "t"), other)
    with pytest.raises(MeetingError) as error:
        await world.schedule(start + timedelta(minutes=30))
    assert error.value.code == "host_busy" and world.meetings.rows == {}
    assert await world.schedule(start + timedelta(minutes=30), force=True)
    with pytest.raises(MeetingError, match="passed"):
        await world.schedule(_in(-1))


async def test_crm_failure_keeps_the_meeting_and_the_reconciler_finishes(world: World) -> None:
    await world.connect(REP)
    world.portal.down = True
    row = await world.schedule(_in(48))
    assert row["crm_synced"] is False and row["meet_link"]
    world.portal.down = False
    assert (await world.service.reconcile())["synced"] == 1
    assert world.portal.lead[LEAD_LINK] == row["meet_link"] and len(SimulatedMeetingCalendar.events) == 1


async def test_google_failure_leaves_nothing_behind(world: World) -> None:
    await world.connect(REP)

    async def fail(account, draft):
        raise CalendarError("Google is unreachable")

    world.calendar.create = fail
    with pytest.raises(MeetingError) as error:
        await world.schedule(_in(48))
    assert error.value.code == "calendar_error" and world.portal.writes == []
    assert [r["status"] for r in world.meetings.rows.values()] == ["failed"]


async def test_reschedule_keeps_the_link_and_checks_the_revision(world: World) -> None:
    await world.connect(REP)
    row = await world.schedule(_in(48))
    moved = await world.service.reschedule(row["meeting_id"], MeetingInput(start=_in(48.5)), revision=row["revision"])
    assert moved["meet_link"] == row["meet_link"] and world.event(row).start == _in(48.5)
    with pytest.raises(MeetingError) as error:
        await world.service.reschedule(row["meeting_id"], MeetingInput(start=_in(50)), revision=row["revision"])
    assert error.value.code == "conflict"


async def test_a_new_host_at_a_confirmed_time_sends_the_new_link(world: World) -> None:
    await world.connect(REP)
    await world.connect(EBRAHIM)
    start = _in(48)
    row = await world.schedule(start)
    world.leads.steps = [{"workflow_id": "crm-lead-L1", "step_key": f"meeting_confirmed:{start.isoformat()}",
                          "status": "succeeded"}]
    title = await world.service.reschedule(
        row["meeting_id"], MeetingInput(start=start, title="عنوان"), revision=1)
    assert world.starter.notices == []  # a new title is not worth a message
    changed = await world.service.reschedule(
        row["meeting_id"], MeetingInput(start=start, host_user_id=EBRAHIM), revision=title["revision"])
    assert changed["meet_link"] != row["meet_link"] and [n["kind"] for n in world.starter.notices] == ["updated"]
    assert len(SimulatedMeetingCalendar.cancelled) == 1  # the old host's calendar is free again


async def test_cancel_frees_the_calendar_clears_the_crm_and_tells_the_customer(world: World) -> None:
    await world.connect(REP)
    row = await world.schedule(_in(48))
    out = await world.service.cancel(row["meeting_id"])
    assert out["status"] == "cancelled" and out["crm_synced"]
    assert world.portal.lead[LEAD_DATE] == "" and world.portal.lead[LEAD_LINK] == ""
    assert [n["kind"] for n in world.starter.notices] == ["cancelled"] and SimulatedMeetingCalendar.cancelled
    with pytest.raises(MeetingError, match="cancelled"):
        await world.service.cancel(row["meeting_id"])


async def test_revoked_access_asks_the_host_to_reconnect(world: World) -> None:
    await world.connect(REP)
    SimulatedMeetingCalendar.revoked.add(f"sim-host{REP}@emasteryacademy.com")
    with pytest.raises(MeetingError) as error:
        await world.service.availability(REP, date.today() + timedelta(days=1), 30)
    assert error.value.code == "reconnect_needed" and world.meetings.hosts[REP]["status"] == "reconnect_needed"


async def test_availability_marks_busy_slots(world: World) -> None:
    await world.connect(REP)
    day = date.today() + timedelta(days=3)
    ten = datetime.fromisoformat(f"{day}T10:00:00+03:00")
    await world.calendar.create(CalendarAccount(f"host{REP}@emasteryacademy.com", "t"), MeetingDraft("e1", "x", ten, 30))
    slots = (await world.service.availability(REP, day, 30))["slots"]
    assert len(slots) == 16 and [s["start"][11:16] for s in slots if not s["free"]] == ["10:00"]


# ------------------------------------------------------------------ date typed in the CRM


async def test_a_crm_date_gets_its_event_once(world: World) -> None:
    await world.connect(EBRAHIM)
    start = _in(48)
    world.portal.lead[LEAD_DATE] = start.isoformat()
    assert (await world.ensure(start))[0] == "created"
    assert world.portal.lead[LEAD_LINK].startswith("https://meet.google.com/")
    assert (await world.ensure(start))[0] == "ready" and len(SimulatedMeetingCalendar.events) == 1
    link = world.portal.lead[LEAD_LINK]
    world.portal.lead[LEAD_DATE] = _in(72).isoformat()
    assert (await world.ensure(_in(72)))[0] == "moved"
    assert world.portal.lead[LEAD_LINK] == link and len(SimulatedMeetingCalendar.events) == 1


async def test_a_link_the_rep_pasted_is_kept(world: World) -> None:
    await world.connect(REP)
    world.portal.lead[LEAD_LINK] = "https://zoom.us/j/1"
    assert await world.ensure(_in(48)) == ("own_link", None)
    assert world.portal.writes == [] and SimulatedMeetingCalendar.events == {}


async def test_a_deal_keeps_its_link_in_the_deals_own_field(world: World) -> None:
    await world.connect(REP)
    row = await world.service.schedule("deal", 900, MeetingInput(start=_in(48)), source="dashboard", actor="a")
    assert world.portal.deal[DEAL_LINK] == row["meet_link"] and LEAD_LINK not in world.portal.deal
    await world.service.cancel(row["meeting_id"])
    assert world.portal.deal[DEAL_LINK] == ""
    world.portal.deal[DEAL_LINK] = "https://zoom.us/j/1"  # typed by the rep: no second event
    assert await world.ensure(_in(60), entity="deal") == ("own_link", None)


@pytest.mark.parametrize("entity", ["lead", "deal"])
async def test_the_link_of_a_past_meeting_is_not_reused(world: World, entity: str) -> None:
    await world.connect(REP)
    row = await world.service.schedule(entity, 501 if entity == "lead" else 900, MeetingInput(start=_in(48)),
                                       source="dashboard", actor="a")
    world.meetings.rows[row["meeting_id"]]["start_at"] = _in(-48)  # that meeting is over
    outcome, meeting_id = await world.ensure(_in(72), entity=entity)
    assert outcome == "created" and meeting_id != row["meeting_id"]


async def test_a_converted_leads_meeting_follows_the_deal(world: World) -> None:
    await world.connect(REP)
    row = await world.schedule(_in(48))
    assert (await world.ensure(_in(50), entity="deal"))[0] == "moved"
    stored = world.meetings.rows[row["meeting_id"]]
    assert world.portal.deal[DEAL_LINK] == row["meet_link"]
    assert stored["entity"] == "deal" and stored["bitrix_id"] == 900 and len(SimulatedMeetingCalendar.events) == 1


# ------------------------------------------------------------------ reconciliation


async def test_a_move_in_google_reaches_the_crm(world: World) -> None:
    await world.connect(REP)
    row = await world.schedule(_in(48))
    event = world.event(row)
    key = next(iter(SimulatedMeetingCalendar.events))
    SimulatedMeetingCalendar.events[key] = MeetingDraft(event.event_id, event.title, _in(60), 45)
    assert (await world.service.reconcile())["moved"] == 1
    assert datetime.fromisoformat(world.portal.lead[LEAD_DATE]) == _in(60)
    assert (await world.service.reconcile())["moved"] == 0


@pytest.mark.parametrize("change", [{LEAD_DATE: ""}, {"STATUS_ID": "UC_POST"},
                                    {"STATUS_ID": "JUNK", "STATUS_SEMANTIC_ID": "F"}])
async def test_a_meeting_dropped_in_the_crm_frees_the_calendar(world: World, change: dict) -> None:
    await world.connect(REP)
    row = await world.schedule(_in(48))
    world.portal.lead.update(change)
    assert (await world.service.reconcile())["cancelled"] == 1
    assert world.meetings.rows[row["meeting_id"]]["status"] == "cancelled" and SimulatedMeetingCalendar.cancelled
    assert world.starter.notices == []


async def test_an_event_deleted_in_google_is_flagged_once_not_cancelled(world: World) -> None:
    await world.connect(REP)
    row = await world.schedule(_in(48))
    SimulatedMeetingCalendar.cancelled.add(next(iter(SimulatedMeetingCalendar.events)))
    await world.service.reconcile()
    await world.service.reconcile()
    assert len(world.portal.notes) == 1 and world.meetings.rows[row["meeting_id"]]["status"] == "scheduled"


# ------------------------------------------------------------------ the Google adapter


class Google:
    """Google's endpoints, as far as the adapter uses them."""

    def __init__(self) -> None:
        self.events: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.refresh_error: str | None = None
        self.email = "rep@emasteryacademy.com"
        self.scope = " ".join(google.CALENDAR_SCOPES)
        self.revoked = 0
        self.late_link = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/token":
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["refresh_token"] and self.refresh_error:
                return httpx.Response(400, json={"error": self.refresh_error})
            return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600,
                                             "scope": self.scope})
        if path == "/revoke":
            self.revoked += 1
            return httpx.Response(200, json={})
        if path == "/v1/userinfo":
            return httpx.Response(200, json={"email": self.email, "email_verified": True})
        if path.endswith("/freeBusy"):
            return httpx.Response(200, json={"calendars": {"primary": {"busy": [
                {"start": "2026-12-20T08:00:00Z", "end": "2026-12-20T08:30:00Z"}]}}})
        body = json.loads(request.content or b"{}")
        if request.method == "POST":
            if body["id"] in self.events:
                return httpx.Response(409, json={"error": {"message": "exists"}})
            self.events[body["id"]] = {**body, "status": "confirmed"}
            if not self.late_link:
                self.events[body["id"]]["hangoutLink"] = "https://meet.google.com/a"
            return httpx.Response(200, json=self.events[body["id"]])
        event = self.events.get(path.rsplit("/", 1)[1])
        if event is None:
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        if request.method == "DELETE":
            event["status"] = "cancelled"
            return httpx.Response(204)
        event.update(body)
        event["hangoutLink"] = "https://meet.google.com/a"
        return httpx.Response(200, json=event)


@pytest.fixture
def api(monkeypatch):
    google._access.clear()

    async def no_sleep(_):
        return None

    monkeypatch.setattr(google.asyncio, "sleep", no_sleep)
    server = Google()
    client = google.GoogleMeetCalendar(client_id="c", client_secret="s", redirect_uri="https://a/cb",
                                       workspace_domain="emasteryacademy.com", transport=httpx.MockTransport(server))
    return client, server


def _draft(event_id: str | None = None) -> MeetingDraft:
    return MeetingDraft(event_id or uuid.uuid4().hex, "جلسة", datetime(2026, 12, 20, 8, tzinfo=UTC), 30,
                        guests=("sara@elite.sa",))


ACCOUNT = CalendarAccount("rep@emasteryacademy.com", "rt")


async def test_google_create_is_idempotent_silent_and_waits_for_the_link(api) -> None:
    client, server = api
    server.late_link = True
    draft = _draft()
    event = await client.create(ACCOUNT, draft)
    assert event.link == "https://meet.google.com/a" and event.duration_minutes == 30
    assert (await client.create(ACCOUNT, draft)).id == event.id and len(server.events) == 1
    writes = [r for r in server.requests if r.method in ("POST", "PATCH") and "/events" in r.url.path]
    assert writes and all(r.url.params["sendUpdates"] == "none" for r in writes)  # only we email the customer
    await client.cancel(ACCOUNT, draft.event_id)
    assert (await client.get(ACCOUNT, draft.event_id)).cancelled
    await client.cancel(ACCOUNT, "0" * 32)  # already gone: fine
    assert len([r for r in server.requests if r.url.path == "/token"]) == 1  # the access token is reused


async def test_google_consent_url_and_account_checks(api) -> None:
    client, server = api
    query = parse_qs(urlsplit(client.authorize_url(state="st", code_challenge="ch")).query)
    assert query["access_type"] == ["offline"] and query["code_challenge_method"] == ["S256"]
    assert query["hd"] == ["emasteryacademy.com"] and "calendar.events" in query["scope"][0]
    assert (await client.exchange_code("code", code_verifier="v")).email == "rep@emasteryacademy.com"
    server.email = "someone@gmail.com"
    with pytest.raises(CalendarError, match="emasteryacademy.com"):
        await client.exchange_code("code", code_verifier="v")
    server.scope = "openid"
    with pytest.raises(CalendarError, match="permissions"):
        await client.exchange_code("code", code_verifier="v")
    assert server.revoked == 2  # grants we refuse are given back


async def test_google_revoked_refresh_token(api) -> None:
    client, server = api
    server.refresh_error = "invalid_grant"
    with pytest.raises(CalendarAccessRevoked):
        await client.busy(ACCOUNT, _in(1), _in(2))
    server.refresh_error = "invalid_client"
    with pytest.raises(CalendarError) as error:
        await client.busy(ACCOUNT, _in(1), _in(2))
    assert not isinstance(error.value, CalendarAccessRevoked)  # our configuration, not the host's access


def test_registry_and_ports() -> None:
    base = dict(google_meet_enabled=True, meeting_provider="google", google_client_id=None, google_client_secret=None,
                environment="production", api_public_base_url="https://api.example.com")
    for change, reason in (({}, "not configured"), ({"google_meet_enabled": False}, "switched off"),
                           ({"meeting_provider": "simulator"}, "not allowed in production")):
        with pytest.raises(IntegrationUnavailableError, match=reason):
            get_meeting_calendar(SimpleNamespace(**{**base, **change}))
    assert isinstance(SimulatedMeetingCalendar(), MeetingCalendar)


async def test_stored_simulator_is_shared_between_processes() -> None:
    from app.modules.integrations.infrastructure.bitrix.simulator import MemorySimStore
    from app.modules.integrations.infrastructure.google.simulator import StoredMeetingCalendar

    store = MemorySimStore()
    api, worker = (StoredMeetingCalendar(store, redirect_uri="http://localhost/cb") for _ in range(2))
    draft = MeetingDraft("ab" * 16, "Session", _in(5), 30, guests=("sara@corp.com",))
    created = await api.create(ACCOUNT, draft)
    assert await worker.get(ACCOUNT, draft.event_id) == created
    assert len(await worker.busy(ACCOUNT, _in(4), _in(6))) == 1
    await worker.cancel(ACCOUNT, draft.event_id)
    seen = await api.get(ACCOUNT, draft.event_id)
    assert seen and seen.cancelled and await api.busy(ACCOUNT, _in(4), _in(6)) == []


def test_a_meeting_that_ended_is_shown_as_done() -> None:
    row = {"status": "scheduled", "duration_minutes": 30, "google_event_id": "x"}
    assert view({**row, "start_at": _in(-1)})["status"] == "done"
    assert view({**row, "start_at": _in(0)})["status"] == "scheduled"
    assert "google_event_id" not in view({**row, "start_at": _in(1)})
