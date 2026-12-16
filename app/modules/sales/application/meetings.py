"""Staff-scheduled meetings on Google Meet.

A meeting starts in one of two places, and both end in the same state:

- **Dashboard / AI tools**: the staff member picks host, time and guests. The event goes into the
  host's Google Calendar, then its date and Meet link are written to the CRM record.
- **CRM**: the rep only fills the date. The lead/deal journey calls ``ensure_for_record`` before it
  confirms, which creates (or moves) the event and writes the link back.

Customers are told by the journey alone (confirmation, reminders), because it reacts to the CRM
date. Two cases have no CRM date change to react to: a cancellation, and a new link or a repeated
time. Those go through ``MeetingNoticeWorkflow``. Google itself never emails the customer.

The host is the record's rep when they connected Google, else ``CRM_MEETING_FALLBACK_HOST_ID``.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from app.core.config import Settings
from app.core.crypto import TokenCipher
from app.core.email_address import clean_email
from app.core.errors import DomainError, IntegrationUnavailableError
from app.modules.integrations.application.ports import CrmProvider, MeetingCalendar
from app.modules.integrations.domain.errors import CalendarAccessRevoked, CalendarError, CrmError, CrmRecordNotFound
from app.modules.integrations.domain.models import (
    CalendarAccount,
    CalendarEvent,
    CrmRecord,
    CustomField,
    EntityKind,
    EntityRef,
    MeetingDraft,
    RecordChanges,
    StageGroup,
)
from app.modules.messaging.application.b2b_email import recipient_allowed
from app.modules.sales.application.admin_crm import SalesAcademyCrm
from app.modules.sales.application.crm import custom_text, custom_value, int_id, parse_crm_datetime, ref
from app.modules.sales.application.journey_control import journey_lead_key
from app.modules.sales.domain.models import LeadStage, resolve_lead_stage
from app.modules.sales.infrastructure.meeting_repository import ActiveMeetingExists, MeetingRepository
from app.platform.calendar import BusinessCalendar

logger = logging.getLogger("app.crm.meetings")
STATE_MINUTES = 10
SLOT_MINUTES = 30
# Scheduling moves a lead that sits in one of these to the "Meeting Scheduled" status.
BEFORE_MEETING = frozenset({
    LeadStage.NEW, LeadStage.CONTACT_ATTEMPT, LeadStage.NO_ANSWER, LeadStage.CONTACTED,
    LeadStage.MEETING_RESCHEDULE, LeadStage.NURTURE,
})


class MeetingError(DomainError):
    """``code``: host_not_connected | reconnect_needed | host_busy | meeting_exists | conflict |
    not_found | invalid | calendar_error | crm_error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class MeetingInput:
    start: datetime
    duration_minutes: int = 30
    host_user_id: int | None = None
    title: str | None = None
    agenda: str | None = None
    guests: tuple[str, ...] = ()
    force: bool = False  # schedule although the host is busy


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def view(row: dict[str, Any]) -> dict[str, Any]:
    """A meeting for the API: no internal ids beyond what the dashboard needs."""
    out = {key: value for key, value in row.items() if key != "google_event_id"}
    start = out.get("start_at")
    if out.get("status") == "scheduled" and isinstance(start, datetime):
        ends = (start if start.tzinfo else start.replace(tzinfo=UTC)) + timedelta(minutes=out["duration_minutes"])
        if ends < datetime.now(UTC):  # the row itself closes when the record gets its next meeting
            out["status"] = "done"
    for key in ("start_at", "created_at", "updated_at"):
        value = out.get(key)
        if isinstance(value, datetime):
            out[key] = (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    return out


class MeetingService:
    def __init__(
        self, meetings: MeetingRepository, leads: Any, crm: CrmProvider | None, calendar: MeetingCalendar | None,
        starter: Any, settings: Settings,
    ) -> None:
        self._meetings = meetings
        self._leads = leads  # CrmRepository
        self._crm = crm
        self._calendar_or_none = calendar
        self._starter = starter
        self._settings = settings

    @property
    def _calendar(self) -> MeetingCalendar:
        if self._calendar_or_none is None:
            raise IntegrationUnavailableError("Google Meet scheduling is not available")
        return self._calendar_or_none

    # ------------------------------------------------------------------ hosts

    async def connect_url(self, crm_user_id: int, *, admin: str | None) -> str:
        """Google's consent page for one CRM user. The callback is tied to it by a one-time state."""
        TokenCipher(self._settings.google_token_key)  # fail before the host signs in, not after
        user = await self._crm.get_user(str(crm_user_id)) if self._crm else None
        if user is None:
            raise MeetingError("not_found", f"CRM user {crm_user_id} not found")
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        await self._meetings.save_state(
            _hash(state), crm_user_id=crm_user_id, verifier=verifier, created_by=admin,
            expires_at=datetime.now(UTC) + timedelta(minutes=STATE_MINUTES))
        return self._calendar.authorize_url(state=state, code_challenge=challenge, login_hint=user.email)

    async def finish_connect(self, *, state: str, code: str) -> int:
        row = await self._meetings.take_state(_hash(state))
        if row is None:
            raise MeetingError("invalid", "This sign-in link expired or was already used")
        account = await self._calendar.exchange_code(code, code_verifier=row["code_verifier"])
        await self._meetings.save_account(
            row["crm_user_id"], email=account.email, connected_by=row["created_by"],
            token_enc=TokenCipher(self._settings.google_token_key).encrypt(account.refresh_token))
        logger.info("crm_google_host_connected", extra={"crm_user_id": row["crm_user_id"]})
        return int(row["crm_user_id"])

    async def cancel_connect(self, state: str) -> None:
        await self._meetings.take_state(_hash(state))

    async def disconnect(self, crm_user_id: int) -> None:
        row = await self._meetings.account(crm_user_id)
        if row is None:
            raise MeetingError("not_found", "This host is not connected")
        try:
            token = TokenCipher(self._settings.google_token_key).decrypt(row["refresh_token_enc"])
            await self._calendar.revoke(CalendarAccount(row["google_email"], token))
        except (IntegrationUnavailableError, CalendarError):
            logger.warning("crm_google_revoke_failed", extra={"crm_user_id": crm_user_id})
        await self._meetings.delete_account(crm_user_id)

    async def _account(self, crm_user_id: int) -> CalendarAccount:
        row = await self._meetings.account(crm_user_id)
        if row is None:
            raise MeetingError("host_not_connected", "The host has not connected a Google account")
        if row["status"] != "connected":
            raise MeetingError("reconnect_needed", "The host must connect Google again")
        return CalendarAccount(row["google_email"],
                               TokenCipher(self._settings.google_token_key).decrypt(row["refresh_token_enc"]))

    async def _host(self, wanted: int | None, assignee: int | None) -> int:
        """The chosen host; else the rep, else the fallback host, whichever is connected."""
        if wanted:
            return wanted
        connected = {a["crm_user_id"] for a in await self._meetings.accounts() if a["status"] == "connected"}
        for candidate in (assignee, self._settings.crm_meeting_fallback_host_id):
            if candidate in connected:
                return int(candidate)
        raise MeetingError("host_not_connected", "Neither the rep nor the fallback host has connected Google")

    async def _on_calendar(self, host: int, call: Any) -> Any:
        """Run ``call(account)``; a revoked access marks the host and becomes a clear error."""
        account = await self._account(host)
        try:
            return await call(account)
        except CalendarAccessRevoked as exc:
            await self._meetings.mark_reconnect(host, str(exc))
            raise MeetingError("reconnect_needed", "The host must connect Google again") from None
        except CalendarError as exc:
            raise MeetingError("calendar_error", str(exc)) from None

    # ------------------------------------------------------------------ availability

    async def availability(self, host_user_id: int, day: date, duration: int) -> dict[str, Any]:
        """The day's slots inside KSA working hours, free or taken in the host's calendar."""
        hours = BusinessCalendar()
        opens = datetime.combine(day, hours.day_start, hours.tz)
        closes = datetime.combine(day, hours.day_end, hours.tz)
        busy = await self._on_calendar(host_user_id, lambda account: self._calendar.busy(account, opens, closes))
        now, slots, start = datetime.now(UTC), [], opens
        while start + timedelta(minutes=duration) <= closes:
            end = start + timedelta(minutes=duration)
            slots.append({"start": start.isoformat(), "end": end.isoformat(),
                          "free": start > now and not any(b.start < end and b.end > start for b in busy)})
            start += timedelta(minutes=SLOT_MINUTES)
        return {"host_user_id": host_user_id, "date": day.isoformat(), "duration_minutes": duration,
                "working_day": day.weekday() not in hours.weekend, "slots": slots}

    async def _busy_at(self, host: int, start: datetime, duration: int, *, ignore: dict[str, Any] | None = None) -> bool:
        end = start + timedelta(minutes=duration)
        busy = await self._on_calendar(host, lambda account: self._calendar.busy(account, start, end))
        if ignore and ignore["host_user_id"] == host:  # moving a meeting never collides with itself
            own = (ignore["start_at"], ignore["start_at"] + timedelta(minutes=ignore["duration_minutes"]))
            busy = [slot for slot in busy if (slot.start, slot.end) != own]
        return bool(busy)

    # ------------------------------------------------------------------ schedule, move, cancel

    async def _check_new(self, entity: str, bitrix_id: int, data: MeetingInput) -> tuple[CrmRecord, int]:
        """The record and the host of a new meeting, or why it cannot be scheduled."""
        self._check_time(data.start, data.duration_minutes)
        record = await self._record(entity, bitrix_id)
        if await self._active(entity, bitrix_id, await self._lead_row(entity, bitrix_id)):
            raise MeetingError("meeting_exists", "This record already has a scheduled meeting: move it instead")
        host = await self._host(data.host_user_id, int_id(record.assignee_id))
        if not data.force and await self._busy_at(host, data.start, data.duration_minutes):
            raise MeetingError("host_busy", "The host is busy at this time")
        return record, host

    async def _check_move(self, meeting_id: str, data: MeetingInput) -> tuple[dict[str, Any], CrmRecord, int]:
        row = await self._scheduled(meeting_id)
        self._check_time(data.start, data.duration_minutes)
        record = await self._record(row["entity"], row["bitrix_id"])
        host = data.host_user_id or row["host_user_id"]
        moved = data.start != row["start_at"] or host != row["host_user_id"] or (
            data.duration_minutes != row["duration_minutes"])
        if moved and not data.force and await self._busy_at(host, data.start, data.duration_minutes, ignore=row):
            raise MeetingError("host_busy", "The host is busy at this time")
        return row, record, host

    async def preview(self, entity: str, bitrix_id: int, data: MeetingInput) -> dict[str, Any]:
        """Every check of ``schedule`` without creating anything: who would host it and who would be told."""
        record, host = await self._check_new(entity, bitrix_id, data)
        return await self._preview(record, host, data)

    async def preview_move(self, meeting_id: str, data: MeetingInput) -> dict[str, Any]:
        row, record, host = await self._check_move(meeting_id, data)
        return {**await self._preview(record, host, data), "revision": row["revision"], "now": view(row)}

    async def scheduled(self, meeting_id: str) -> dict[str, Any]:
        return view(await self._scheduled(meeting_id))

    async def _preview(self, record: CrmRecord, host: int, data: MeetingInput) -> dict[str, Any]:
        entity, bitrix_id = record.ref.kind.value, int(record.ref.id)
        name, email, company = await self._customer(record, await self._lead_row(entity, bitrix_id))
        return {"entity": entity, "bitrix_id": bitrix_id, "customer_name": name, "company": company,
                "customer_has_email": bool(email), "host_user_id": host, "start_at": data.start.isoformat(),
                "duration_minutes": data.duration_minutes, "title": data.title, "agenda": data.agenda,
                "guests": list(data.guests)}

    async def schedule(self, entity: str, bitrix_id: int, data: MeetingInput, *, source: str, actor: str | None) -> dict:
        record, host = await self._check_new(entity, bitrix_id, data)
        row = await self._create(record, host, data, source=source, actor=actor)
        return view(await self._publish(row, record, notice=await self._already_told(row)))

    async def reschedule(self, meeting_id: str, data: MeetingInput, *, revision: int) -> dict:
        row, record, host = await self._check_move(meeting_id, data)
        old = row
        row = await self._move(row, record, host, data, revision=revision)
        # A new time reaches the customer through the journey; it stays silent on a time it confirmed before.
        changed = (row["start_at"], row["meet_link"]) != (old["start_at"], old["meet_link"])
        return view(await self._publish(row, record, notice=changed and await self._already_told(row)))

    async def cancel(self, meeting_id: str, *, notify: bool = True) -> dict:
        """Deletes the event, clears the CRM date and link and, unless told not to, informs the customer."""
        row = await self._scheduled(meeting_id)
        await self._delete_event(row)
        await self._meetings.update(meeting_id, status="cancelled", crm_synced=False)
        await self._clear_crm(row)
        if notify:
            await self._notice(row, "cancelled")
        await self._wake(row)
        return view(await self._meetings.get(meeting_id) or row)

    async def ensure_for_record(
        self, record: CrmRecord, start: datetime, *, entity: str, lead_row: dict[str, Any] | None
    ) -> tuple[str, str | None]:
        """The journey is about to confirm ``start`` (set in the CRM): make the calendar agree.
        Returns (outcome, meeting id). Raises ``MeetingError`` when no host can take it."""
        bitrix_id = int(record.ref.id)
        row = await self._active(entity, bitrix_id, lead_row)
        if row is not None and row["entity"] != entity:  # the lead was converted: its meeting follows the deal
            await self._meetings.reassign(row["meeting_id"], entity=entity, bitrix_id=bitrix_id)
            row = await self._meetings.get(row["meeting_id"]) or row
        link = custom_text(record, CustomField.MEETING_LINK)
        if row is not None:
            if row["start_at"] == start and row["meet_link"]:
                if not link:
                    await self._sync_crm(row, record)
                return "ready", row["meeting_id"]
            data = MeetingInput(start=start, duration_minutes=row["duration_minutes"], title=row["title"],
                                agenda=row["agenda"], guests=tuple(row["guests"]))
            row = await self._move(row, record, row["host_user_id"], data, revision=row["revision"])
            await self._sync_crm(row, record)
            return "moved", row["meeting_id"]
        if link and not await self._meetings.made_link(link):
            return "own_link", None  # the rep pasted a link of their own: keep it (a past meeting's is replaced)
        host = await self._host(None, int_id(record.assignee_id))
        data = MeetingInput(start=start, duration_minutes=self._settings.crm_meeting_duration_minutes)
        row = await self._create(record, host, data, source="bitrix", actor=None)
        await self._sync_crm(row, record)
        return "created", row["meeting_id"]

    # ------------------------------------------------------------------ steps

    async def _active(self, entity: str, bitrix_id: int, lead_row: dict[str, Any] | None) -> dict[str, Any] | None:
        """The record's scheduled meeting; for a deal, also the one made on the lead it came from."""
        row = await self._meetings.active(entity, bitrix_id)
        if row is None and entity == "deal" and lead_row and lead_row.get("bitrix_lead_id"):
            row = await self._meetings.active("lead", int(lead_row["bitrix_lead_id"]))
        return row

    @staticmethod
    def _check_time(start: datetime, duration: int) -> None:
        if start.tzinfo is None:
            raise MeetingError("invalid", "The start time needs a time zone")
        if start <= datetime.now(UTC):
            raise MeetingError("invalid", "The meeting time has passed")
        if not 10 <= duration <= 240:
            raise MeetingError("invalid", "A meeting takes 10 to 240 minutes")

    async def _record(self, entity: str, bitrix_id: int) -> CrmRecord:
        return await SalesAcademyCrm(self._leads, self._crm, self._settings).record(entity, bitrix_id)

    async def _scheduled(self, meeting_id: str) -> dict[str, Any]:
        row = await self._meetings.get(meeting_id)
        if row is None:
            raise MeetingError("not_found", "Meeting not found")
        if row["status"] != "scheduled":
            raise MeetingError("conflict", f"This meeting is {row['status']}")
        return row

    async def _lead_row(self, entity: str, bitrix_id: int) -> dict[str, Any] | None:
        if entity == "lead":
            return await self._leads.get_lead_by_bitrix(bitrix_id)
        return await self._leads.get_lead_by_deal(bitrix_id)

    async def _customer(self, record: CrmRecord, lead_row: dict[str, Any] | None) -> tuple[str, str | None, str | None]:
        """(name, email, company) like the journey's own messages read them."""
        person = record
        if record.ref.kind == EntityKind.DEAL and record.contact_id:
            person = await self._crm.get(EntityRef(EntityKind.CONTACT, str(record.contact_id))) or record
        row = lead_row or {}
        return (
            person.full_name or row.get("full_name") or "",
            clean_email(person.email or row.get("email")),
            row.get("company") or record.company or record.title,
        )

    def _draft(self, row: dict[str, Any], email: str | None) -> MeetingDraft:
        guests = [email] if email and recipient_allowed(self._settings, email) else []
        guests += [guest for guest in row["guests"] if guest not in guests]
        # Guests read the description, so it holds the agenda only (never a CRM link or notes).
        return MeetingDraft(
            event_id=row["google_event_id"], title=row["title"], start=row["start_at"],
            duration_minutes=row["duration_minutes"], guests=tuple(guests), description=row["agenda"] or "")

    async def _create(
        self, record: CrmRecord, host: int, data: MeetingInput, *, source: str, actor: str | None
    ) -> dict[str, Any]:
        entity, bitrix_id = record.ref.kind.value, int(record.ref.id)
        lead_row = await self._lead_row(entity, bitrix_id)
        name, email, company = await self._customer(record, lead_row)
        meeting_id = uuid.uuid4().hex  # hex is a valid Google event id
        try:
            await self._meetings.insert({
                "meeting_id": meeting_id, "entity": entity, "bitrix_id": bitrix_id,
                "lead_id": str(lead_row["lead_id"]) if lead_row else None, "customer_name": name[:200],
                "company": (company or "")[:200] or None, "host_user_id": host, "start_at": data.start,
                "duration_minutes": data.duration_minutes, "agenda": data.agenda, "guests": list(data.guests),
                "title": (data.title or f"جلسة أكاديمية المبيعات | {company or name}")[:200], "source": source,
                "created_by": actor,
            })
        except ActiveMeetingExists:
            raise MeetingError("meeting_exists", "This record already has a scheduled meeting") from None
        row = {**(await self._meetings.get(meeting_id) or {}), "google_event_id": meeting_id}
        try:
            event = await self._on_calendar(host, lambda account: self._calendar.create(account, self._draft(row, email)))
        except Exception as exc:
            await self._meetings.update(meeting_id, status="failed", last_error=str(exc))
            await self._drop_event(host, meeting_id)  # it may exist (timeout after Google accepted it)
            raise
        return await self._save_event(row, event)

    async def _move(
        self, row: dict[str, Any], record: CrmRecord, host: int, data: MeetingInput, *, revision: int
    ) -> dict[str, Any]:
        _, email, _ = await self._customer(record, await self._lead_row(row["entity"], row["bitrix_id"]))
        old = dict(row)
        row = {**row, "host_user_id": host, "start_at": data.start, "duration_minutes": data.duration_minutes,
               "title": (data.title or row["title"])[:200], "agenda": data.agenda, "guests": list(data.guests)}
        changed_host = host != old["host_user_id"]
        if changed_host or not row["google_event_id"]:
            row["google_event_id"] = uuid.uuid4().hex
        if revision != old["revision"]:
            raise MeetingError("conflict", "Somebody else changed this meeting: reload it")
        call = self._calendar.create if changed_host or not old["meet_link"] else self._calendar.update
        event = await self._on_calendar(host, lambda account: call(account, self._draft(row, email)))
        saved = await self._meetings.update(
            row["meeting_id"], revision=revision, host_user_id=host, start_at=data.start,
            duration_minutes=data.duration_minutes, title=row["title"], agenda=row["agenda"], guests=row["guests"],
            google_event_id=event.id, event_url=event.url, meet_link=event.link, crm_synced=False, last_error=None)
        if not saved:
            raise MeetingError("conflict", "Somebody else changed this meeting: reload it")
        if changed_host:
            await self._drop_event(old["host_user_id"], old["google_event_id"])
        return await self._meetings.get(row["meeting_id"]) or row

    async def _save_event(self, row: dict[str, Any], event: CalendarEvent) -> dict[str, Any]:
        await self._meetings.update(row["meeting_id"], google_event_id=event.id, event_url=event.url, meet_link=event.link)
        return await self._meetings.get(row["meeting_id"]) or row

    async def _delete_event(self, row: dict[str, Any]) -> None:
        if row["google_event_id"]:
            await self._on_calendar(row["host_user_id"], lambda a: self._calendar.cancel(a, row["google_event_id"]))

    async def _drop_event(self, host: int, event_id: str | None) -> None:
        """Best effort: a leftover event is untidy, not harmful."""
        if not event_id:
            return
        try:
            await self._on_calendar(host, lambda account: self._calendar.cancel(account, event_id))
        except DomainError:
            logger.warning("crm_meeting_old_event_left", extra={"host": host, "event_id": event_id})

    # ------------------------------------------------------------------ CRM and journey

    @staticmethod
    def _date_field(entity: str) -> str:
        return (CustomField.MEETING_AT if entity == "lead" else CustomField.DEAL_MEETING_AT).value

    def _crm_time(self, record: CrmRecord) -> datetime | None:
        return parse_crm_datetime(custom_value(record, CustomField(self._date_field(record.ref.kind.value))))

    async def _crm_write(self, target: EntityRef, custom: dict[str, Any], status: str | None = None) -> None:
        await self._crm.update(target, RecordChanges(status=status, custom=custom))

    async def _sync_crm(self, row: dict[str, Any], record: CrmRecord, *, status: str | None = None) -> None:
        """Date and link in one update. A CRM failure leaves ``crm_synced = 0`` for the reconciler."""
        local = row["start_at"].astimezone(BusinessCalendar().tz)
        try:
            await self._crm_write(record.ref, {self._date_field(row["entity"]): local,
                                               CustomField.MEETING_LINK.value: row["meet_link"]}, status)
        except CrmError as exc:
            logger.warning("crm_meeting_sync_failed", extra={"meeting_id": row["meeting_id"]})
            await self._meetings.update(row["meeting_id"], last_error=f"crm: {exc}")
            return
        await self._meetings.update(row["meeting_id"], crm_synced=True, last_error=None)

    async def _clear_crm(self, row: dict[str, Any]) -> None:
        """Empty the date and link of a cancelled meeting, unless the rep already typed another date."""
        target = ref(row["entity"], row["bitrix_id"])
        try:
            record = await self._crm.get(target)
            if record is not None and self._crm_time(record) == row["start_at"]:
                await self._crm_write(target, {self._date_field(row["entity"]): "", CustomField.MEETING_LINK.value: ""})
        except CrmRecordNotFound:
            pass
        except CrmError as exc:
            await self._meetings.update(row["meeting_id"], last_error=f"crm: {exc}")
            return
        await self._meetings.update(row["meeting_id"], crm_synced=True, last_error=None)

    async def _meeting_status(self, record: CrmRecord) -> str | None:
        """The "Meeting Scheduled" status for a lead that is not there yet (None = leave it)."""
        if record.ref.kind != EntityKind.LEAD:
            return None
        mapping = await self._leads.stage_map("lead")
        if resolve_lead_stage(record.status, mapping, record.stage_group) not in BEFORE_MEETING:
            return None
        rows = [item for item in await self._leads.list_stage_map()
                if item["entity_type"] == "lead" and item["semantic_key"] == LeadStage.MEETING.value]
        return max(rows, key=lambda item: item.get("sort_order") or 0)["bitrix_stage_id"] if rows else None

    async def _publish(self, row: dict[str, Any], record: CrmRecord, *, notice: bool) -> dict[str, Any]:
        """CRM update, then wake the journey, which tells the customer (``notice``: it will not, so we do)."""
        await self._sync_crm(row, record, status=await self._meeting_status(record))
        if notice:
            await self._notice(row, "updated")
        await self._wake(row)
        return await self._meetings.get(row["meeting_id"]) or row

    async def _workflow_id(self, row: dict[str, Any]) -> str | None:
        if row["entity"] == "deal":
            return f"crm-deal-{row['bitrix_id']}"
        lead = await self._leads.get_lead_by_bitrix(row["bitrix_id"])
        return f"crm-lead-{await journey_lead_key(self._leads, lead)}" if lead else None

    async def _already_told(self, row: dict[str, Any]) -> bool:
        """The journey confirms each time once. Back to a time it confirmed before (cancelled and
        booked again, or moved there and back) it would stay silent."""
        workflow_id = await self._workflow_id(row)
        if workflow_id is None:
            return False
        key = f"meeting_confirmed:{row['start_at'].isoformat()}"
        return any(step["step_key"] == key and step["status"] == "succeeded"
                   for step in await self._leads.list_steps([workflow_id]))

    async def _notice(self, row: dict[str, Any], kind: str) -> None:
        try:
            await self._starter.start_meeting_notice({
                "kind": kind, "meeting_id": row["meeting_id"], "revision": row["revision"], "entity": row["entity"],
                "bitrix_id": row["bitrix_id"], "lead_id": row["lead_id"], "meeting_at": row["start_at"].isoformat()})
        except Exception:  # noqa: BLE001 - the meeting itself is done; show it to staff instead
            logger.exception("crm_meeting_notice_failed", extra={"meeting_id": row["meeting_id"]})
            await self._meetings.update(row["meeting_id"], last_error="The customer message could not be started")

    async def _wake(self, row: dict[str, Any]) -> None:
        """Faster than waiting for the CRM's webhook, which wakes the journey too."""
        try:
            if row["entity"] == "deal":
                await self._starter.signal_deal_journey(row["bitrix_id"])
            else:
                lead = await self._leads.get_lead_by_bitrix(row["bitrix_id"])
                if lead:
                    await self._starter.signal_lead_journey(await journey_lead_key(self._leads, lead))
        except Exception:  # noqa: BLE001
            logger.exception("crm_meeting_wake_failed", extra={"meeting_id": row["meeting_id"]})

    # ------------------------------------------------------------------ reconciliation

    async def reconcile(self) -> dict[str, int]:
        """Keep the CRM and the calendar equal for upcoming meetings. ``start_at`` is what both last
        agreed on, so the side that differs is the side somebody changed; the CRM wins a tie."""
        for row in await self._meetings.cancelled_unsynced():
            await self._clear_crm(row)
        stats = {"checked": 0, "synced": 0, "moved": 0, "cancelled": 0, "errors": 0}
        for row in await self._meetings.upcoming():
            stats["checked"] += 1
            try:
                outcome = await self._reconcile_one(row)
                if outcome:
                    stats[outcome] += 1
            except Exception as exc:  # noqa: BLE001 - one meeting never blocks the others
                stats["errors"] += 1
                await self._meetings.update(row["meeting_id"], last_error=str(exc))
                logger.warning("crm_meeting_reconcile_failed", extra={"meeting_id": row["meeting_id"]})
        return stats

    async def _reconcile_one(self, row: dict[str, Any]) -> str | None:
        target = ref(row["entity"], row["bitrix_id"])
        try:
            record = await self._crm.get(target)
        except CrmRecordNotFound:
            record = None
        if record is None or record.stage_group == StageGroup.LOST:
            return await self._close(row)
        if not row["meet_link"]:
            created = row["created_at"].replace(tzinfo=UTC)
            if datetime.now(UTC) - created > timedelta(minutes=10):  # the process died while creating it
                await self._meetings.update(row["meeting_id"], status="failed", last_error="Creating the event was interrupted")
            return None
        if not row["crm_synced"]:
            await self._sync_crm(row, record, status=await self._meeting_status(record))
            await self._wake(row)
            return "synced"
        crm_time = self._crm_time(record)
        stage = resolve_lead_stage(record.status, await self._leads.stage_map("lead"), record.stage_group) \
            if row["entity"] == "lead" else None
        if crm_time is None or (stage == LeadStage.MEETING_RESCHEDULE and crm_time == row["start_at"]):
            return await self._close(row)  # the rep cleared the date, or marked it postponed
        if crm_time != row["start_at"]:
            # The journey does this before confirming; one started by an older release does not.
            lead_row = await self._lead_row(row["entity"], row["bitrix_id"])
            if crm_time > datetime.now(UTC):
                await self.ensure_for_record(record, crm_time, entity=row["entity"], lead_row=lead_row)
            return "moved"
        event = await self._on_calendar(
            row["host_user_id"], lambda account: self._calendar.get(account, row["google_event_id"]))
        if event is None or event.cancelled:
            # Deleted in Google: the staff member did not cancel with the customer, so ask instead of guessing.
            if not row["last_error"]:
                await self._crm.add_note(target, "⚠️ حُذف موعد هذا العميل من تقويم Google. ألغِ الموعد أو غيّره من "
                                                 "لوحة المبيعات ليصل التحديث للعميل.")
            await self._meetings.update(row["meeting_id"], last_error="The event was deleted in Google Calendar")
            return None
        if event.start and event.start != row["start_at"]:
            await self._meetings.update(
                row["meeting_id"], revision=row["revision"], start_at=event.start, crm_synced=False,
                duration_minutes=event.duration_minutes or row["duration_minutes"])
            fresh = await self._meetings.get(row["meeting_id"]) or row
            await self._publish(fresh, record, notice=await self._already_told(fresh))
            return "moved"
        return None

    async def _close(self, row: dict[str, Any]) -> str:
        """The CRM dropped the meeting: free the host's calendar. The journey already spoke to the customer."""
        await self._delete_event(row)
        await self._meetings.update(row["meeting_id"], status="cancelled", crm_synced=True, last_error=None)
        return "cancelled"


__all__ = ["MeetingError", "MeetingInput", "MeetingService", "view"]
