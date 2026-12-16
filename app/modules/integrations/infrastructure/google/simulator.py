"""Simulated ``MeetingCalendar`` for local work and tests. Never used in production.

``SimulatedMeetingCalendar`` lives in memory (tests). ``StoredMeetingCalendar`` keeps the events in
``crm.sim_records`` next to the simulated CRM, because the API creates them and the worker's
reconciler reads them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from app.modules.integrations.domain.errors import CalendarAccessRevoked
from app.modules.integrations.domain.models import BusyTime, CalendarAccount, CalendarEvent, MeetingDraft


class SimulatedMeetingCalendar:
    name = "simulator"
    # Shared by every instance of the process, like the real calendars are: (email, event id) -> draft.
    events: dict[tuple[str, str], MeetingDraft] = {}
    cancelled: set[tuple[str, str]] = set()
    revoked: set[str] = set()

    def __init__(self, *, redirect_uri: str = "http://localhost:8020/api/v1/integrations/google/oauth/callback") -> None:
        self._redirect_uri = redirect_uri

    @classmethod
    def reset(cls) -> None:
        cls.events, cls.cancelled, cls.revoked = {}, set(), set()

    def authorize_url(self, *, state: str, code_challenge: str, login_hint: str | None = None) -> str:
        """Skips Google's page: straight back to our callback."""
        return f"{self._redirect_uri}?{urlencode({'state': state, 'code': login_hint or 'host@example.com'})}"

    async def exchange_code(self, code: str, *, code_verifier: str) -> CalendarAccount:
        self.revoked.discard(f"sim-{code}")  # signing in again grants access again
        return CalendarAccount(email=code, refresh_token=f"sim-{code}")

    async def revoke(self, account: CalendarAccount) -> None:
        self.revoked.add(account.refresh_token)

    def _check(self, account: CalendarAccount) -> None:
        if account.refresh_token in self.revoked:
            raise CalendarAccessRevoked("The host's Google access was revoked or expired")

    def _event(self, key: tuple[str, str]) -> CalendarEvent:
        draft = self.events[key]
        code = draft.event_id[:10].ljust(10, "x")
        return CalendarEvent(
            id=draft.event_id, start=draft.start.astimezone(UTC), duration_minutes=draft.duration_minutes,
            link=f"https://meet.google.com/{code[:3]}-{code[3:7]}-{code[7:]}",
            url=f"https://calendar.google.com/calendar/event?eid={draft.event_id}", cancelled=key in self.cancelled)

    async def busy(self, account: CalendarAccount, start: datetime, end: datetime) -> list[BusyTime]:
        self._check(account)
        out = []
        for (email, event_id), draft in self.events.items():
            finish = draft.start + timedelta(minutes=draft.duration_minutes)
            if email == account.email and (email, event_id) not in self.cancelled and draft.start < end and finish > start:
                out.append(BusyTime(draft.start.astimezone(UTC), finish.astimezone(UTC)))
        return sorted(out, key=lambda slot: slot.start)

    async def create(self, account: CalendarAccount, draft: MeetingDraft) -> CalendarEvent:
        return await self.update(account, draft)

    async def update(self, account: CalendarAccount, draft: MeetingDraft) -> CalendarEvent:
        self._check(account)
        key = (account.email, draft.event_id)
        self.events[key] = draft
        self.cancelled.discard(key)
        return self._event(key)

    async def cancel(self, account: CalendarAccount, event_id: str) -> None:
        self._check(account)
        self.cancelled.add((account.email, event_id))

    async def get(self, account: CalendarAccount, event_id: str) -> CalendarEvent | None:
        self._check(account)
        key = (account.email, event_id)
        return self._event(key) if key in self.events else None


class StoredMeetingCalendar(SimulatedMeetingCalendar):
    """The same calendar, shared by every process through the CRM simulator's store."""

    ENTITY = "calendar_event"

    def __init__(self, store: Any, *, redirect_uri: str) -> None:
        super().__init__(redirect_uri=redirect_uri)
        self._store = store
        self.events, self.cancelled = {}, set()

    async def _load(self) -> None:
        self.events, self.cancelled = {}, set()
        for item in await self._store.all(self.ENTITY):
            key = (item["account"], item["event_id"])
            self.events[key] = MeetingDraft(
                event_id=item["event_id"], title=item["title"], start=datetime.fromisoformat(item["start"]),
                duration_minutes=item["duration_minutes"], guests=tuple(item["guests"]), description=item["description"])
            if item["cancelled"]:
                self.cancelled.add(key)

    async def _save(self, key: tuple[str, str]) -> None:
        draft = self.events.get(key)
        if draft is None:  # cancelling an event that was never created
            return
        await self._store.put(self.ENTITY, int(draft.event_id[:15], 16), {
            "account": key[0], "event_id": draft.event_id, "title": draft.title, "start": draft.start.isoformat(),
            "duration_minutes": draft.duration_minutes, "guests": list(draft.guests), "description": draft.description,
            "cancelled": key in self.cancelled})

    async def busy(self, account: CalendarAccount, start: datetime, end: datetime) -> list[BusyTime]:
        await self._load()
        return await super().busy(account, start, end)

    async def update(self, account: CalendarAccount, draft: MeetingDraft) -> CalendarEvent:
        await self._load()
        event = await super().update(account, draft)
        await self._save((account.email, draft.event_id))
        return event

    async def cancel(self, account: CalendarAccount, event_id: str) -> None:
        await self._load()
        await super().cancel(account, event_id)
        await self._save((account.email, event_id))

    async def get(self, account: CalendarAccount, event_id: str) -> CalendarEvent | None:
        await self._load()
        return await super().get(account, event_id)
