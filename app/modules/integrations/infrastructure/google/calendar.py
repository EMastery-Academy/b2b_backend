"""``MeetingCalendar`` on Google Calendar + Meet.

Each host grants two narrow calendar scopes once (offline access); we act with their refresh token.
Google never emails our customers: every write uses ``sendUpdates=none``, because the journey sends
the meeting details itself. The event id is chosen by us, so creating the same meeting twice gives
the same event.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from app.modules.integrations.domain.errors import CalendarAccessRevoked, CalendarError
from app.modules.integrations.domain.models import BusyTime, CalendarAccount, CalendarEvent, MeetingDraft

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an address, not a secret
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
API = "https://www.googleapis.com/calendar/v3"
CALENDAR_SCOPES = (
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.freebusy",
)
TIME_ZONE = "Asia/Riyadh"
LINK_ATTEMPTS = 5  # Google may create the Meet room a moment after the event

# Access tokens by refresh-token hash, shared by the per-request instances: hash -> (token, expires at).
_access: dict[str, tuple[str, float]] = {}


def _time(value: Any) -> datetime | None:
    text = (value or {}).get("dateTime") if isinstance(value, dict) else value
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(UTC) if text else None


def _event(raw: dict[str, Any]) -> CalendarEvent:
    start, end = _time(raw.get("start")), _time(raw.get("end"))
    video = next((e.get("uri") for e in (raw.get("conferenceData") or {}).get("entryPoints") or []
                  if e.get("entryPointType") == "video"), None)
    return CalendarEvent(
        id=str(raw["id"]),
        start=start,
        duration_minutes=int((end - start).total_seconds() // 60) if start and end else None,
        link=raw.get("hangoutLink") or video,
        url=raw.get("htmlLink"),
        cancelled=raw.get("status") == "cancelled",
    )


class GoogleMeetCalendar:
    name = "google"

    def __init__(
        self, *, client_id: str, client_secret: str, redirect_uri: str, workspace_domain: str = "",
        timeout: float = 15.0, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._domain = workspace_domain.strip().lower()
        self._timeout = timeout
        self._transport = transport

    # ------------------------------------------------------------------ connection

    def authorize_url(self, *, state: str, code_challenge: str, login_hint: str | None = None) -> str:
        query = {
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": " ".join(("openid", "email", *CALENDAR_SCOPES)),
            "access_type": "offline",
            "prompt": "consent",  # always returns a refresh token, also when reconnecting
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        if self._domain:
            query["hd"] = self._domain
        if login_hint:
            query["login_hint"] = login_hint
        return f"{AUTH_URL}?{urlencode(query)}"

    async def exchange_code(self, code: str, *, code_verifier: str) -> CalendarAccount:
        tokens = await self._token({
            "grant_type": "authorization_code", "code": code, "code_verifier": code_verifier,
            "redirect_uri": self._redirect_uri,
        })
        refresh, access = tokens.get("refresh_token"), tokens.get("access_token")
        if not refresh or not access:
            raise CalendarError("Google did not grant offline access")
        try:
            missing = set(CALENDAR_SCOPES) - set(str(tokens.get("scope") or "").split())
            if missing:
                raise CalendarError("The calendar permissions were not ticked on Google's page")
            profile = await self._send("GET", USERINFO_URL, access)
            email = str(profile.get("email") or "").lower()
            if not email or profile.get("email_verified") is False:
                raise CalendarError("Google returned no verified email")
            if self._domain and not email.endswith(f"@{self._domain}"):
                raise CalendarError(f"Connect a {self._domain} account")
        except CalendarError:
            await self.revoke(CalendarAccount("", str(refresh)))  # keep no grant we will not use
            raise
        return CalendarAccount(email=email, refresh_token=str(refresh))

    async def revoke(self, account: CalendarAccount) -> None:
        _access.pop(self._cache_key(account), None)
        try:
            async with self._http() as http:
                await http.post(REVOKE_URL, data={"token": account.refresh_token})
        except httpx.HTTPError:
            pass  # the stored token is deleted anyway

    # ------------------------------------------------------------------ calendar

    async def busy(self, account: CalendarAccount, start: datetime, end: datetime) -> list[BusyTime]:
        data = await self._call(account, "POST", "/freeBusy", json={
            "timeMin": start.astimezone(UTC).isoformat(), "timeMax": end.astimezone(UTC).isoformat(),
            "items": [{"id": "primary"}],
        })
        calendar = (data.get("calendars") or {}).get("primary") or {}
        if calendar.get("errors"):
            raise CalendarError("Google could not read the host's calendar")
        return [BusyTime(_time(slot["start"]), _time(slot["end"])) for slot in calendar.get("busy") or []]

    async def create(self, account: CalendarAccount, draft: MeetingDraft) -> CalendarEvent:
        body = {"id": draft.event_id, **self._body(draft), "conferenceData": {"createRequest": {
            "requestId": draft.event_id, "conferenceSolutionKey": {"type": "hangoutsMeet"}}}}
        raw = await self._call(account, "POST", "/calendars/primary/events", json=body,
                               params={"conferenceDataVersion": 1, "sendUpdates": "none"}, conflict_ok=True)
        if raw is None:  # this event exists already: an earlier attempt got through
            return await self.update(account, draft)
        return await self._with_link(account, _event(raw))

    async def update(self, account: CalendarAccount, draft: MeetingDraft) -> CalendarEvent:
        raw = await self._call(account, "PATCH", f"/calendars/primary/events/{quote(draft.event_id)}",
                               json={**self._body(draft), "status": "confirmed"},
                               params={"conferenceDataVersion": 1, "sendUpdates": "none"})
        return await self._with_link(account, _event(raw))

    async def cancel(self, account: CalendarAccount, event_id: str) -> None:
        await self._call(account, "DELETE", f"/calendars/primary/events/{quote(event_id)}",
                         params={"sendUpdates": "none"}, missing_ok=True)

    async def get(self, account: CalendarAccount, event_id: str) -> CalendarEvent | None:
        raw = await self._call(account, "GET", f"/calendars/primary/events/{quote(event_id)}", missing_ok=True)
        return _event(raw) if raw else None

    # ------------------------------------------------------------------ plumbing

    @staticmethod
    def _body(draft: MeetingDraft) -> dict[str, Any]:
        start = draft.start.astimezone(UTC)
        return {
            "summary": draft.title,
            "description": draft.description,
            "start": {"dateTime": start.isoformat(), "timeZone": TIME_ZONE},
            "end": {"dateTime": (start + timedelta(minutes=draft.duration_minutes)).isoformat(), "timeZone": TIME_ZONE},
            "attendees": [{"email": guest} for guest in draft.guests],
            "guestsCanModify": False,
        }

    async def _with_link(self, account: CalendarAccount, event: CalendarEvent) -> CalendarEvent:
        for attempt in range(LINK_ATTEMPTS):
            if event.link:
                return event
            await asyncio.sleep(0.5 * (attempt + 1))
            event = await self.get(account, event.id) or event
        if not event.link:
            raise CalendarError("Google created the event without a Meet link", retryable=True)
        return event

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self._timeout, transport=self._transport)

    def _cache_key(self, account: CalendarAccount) -> str:
        return hashlib.sha256(f"{self._client_id}:{account.refresh_token}".encode()).hexdigest()

    async def _access_token(self, account: CalendarAccount, *, fresh: bool = False) -> str:
        key = self._cache_key(account)
        cached = _access.get(key)
        if cached and not fresh and cached[1] > time.monotonic():
            return cached[0]
        tokens = await self._token({"grant_type": "refresh_token", "refresh_token": account.refresh_token})
        _access[key] = (str(tokens["access_token"]), time.monotonic() + float(tokens.get("expires_in") or 3600) - 120)
        return _access[key][0]

    async def _token(self, data: dict[str, str]) -> dict[str, Any]:
        try:
            async with self._http() as http:
                response = await http.post(
                    TOKEN_URL, data={**data, "client_id": self._client_id, "client_secret": self._client_secret})
        except httpx.HTTPError as exc:
            raise CalendarError(f"Google is unreachable ({type(exc).__name__})", retryable=True) from None
        body = _json(response)
        if response.is_success:
            return body
        code = str(body.get("error") or response.status_code)
        if code == "invalid_grant" and data["grant_type"] == "refresh_token":
            raise CalendarAccessRevoked("The host's Google access was revoked or expired")
        raise CalendarError(f"Google sign-in refused: {code}", retryable=response.status_code >= 500)

    async def _call(
        self, account: CalendarAccount, method: str, path: str, *, conflict_ok: bool = False,
        missing_ok: bool = False, **kwargs: Any,
    ) -> Any:
        try:
            return await self._send(method, API + path, await self._access_token(account), **kwargs)
        except _Status as exc:
            if exc.code == 401:  # the cached token died early: one try with a new one
                try:
                    return await self._send(method, API + path, await self._access_token(account, fresh=True), **kwargs)
                except _Status as again:
                    exc = again
            if (exc.code == 409 and conflict_ok) or (exc.code in (404, 410) and missing_ok):
                return None
            if exc.code == 401:
                raise CalendarAccessRevoked("Google refused the host's access") from None
            raise exc from None

    async def _send(self, method: str, url: str, access_token: str, **kwargs: Any) -> dict[str, Any]:
        try:
            async with self._http() as http:
                response = await http.request(method, url, headers={"Authorization": f"Bearer {access_token}"}, **kwargs)
        except httpx.HTTPError as exc:
            raise CalendarError(f"Google is unreachable ({type(exc).__name__})", retryable=True) from None
        body = _json(response)
        if response.is_success:
            return body
        error = body.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        raise _Status(response.status_code, str(message or "")[:200])


class _Status(CalendarError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Google Calendar answered {code}: {message}", retryable=code in (403, 429) or code >= 500)
        self.code = code


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
