"""Async ActiveCampaign REST (v3) client for B2B Sales Academy contacts.

Marketing mirror only: our ``crm.leads`` / ``crm.lead_tags`` rows stay the source of truth.
The client can reach only an explicit allowlist — sync a contact by email (with B2B custom
field values), find/create a tag, tag a contact, subscribe it to a list, send a custom
event (trackcmp.net) and, from the admin setup only, create the B2B fields / event names and
switch Event Tracking on. For the admin and AI tools it can also look up ONE contact by email (its
tags and automations), list the account's lists and automations, and add one contact to an
automation. It never deletes, never reads contacts in bulk and never edits automations.

The API key (``Api-Token`` header) never appears in logs or exceptions.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import random
import re
import time
from typing import Any

import httpx

from app.modules.integrations.infrastructure.bitrix.client import _RateLimiter

logger = logging.getLogger("app.crm.activecampaign")

# (method, path pattern under /api/3[, query parameter that must be present]). Nothing else is ever called.
_ALLOWED: tuple[tuple[str, re.Pattern[str], str | None], ...] = tuple(
    (entry[0], re.compile(entry[1]), entry[2] if len(entry) > 2 else None)
    for entry in (
        ("POST", r"/contact/sync"),
        ("GET", r"/tags"),
        ("POST", r"/tags"),
        ("POST", r"/contactTags"),
        ("POST", r"/contactLists"),
        ("GET", r"/fields"),
        # Admin setup only (ensure_marketing_setup).
        ("POST", r"/fields"),
        ("POST", r"/fieldRels"),
        ("GET", r"/eventTracking"),
        ("PUT", r"/eventTracking"),
        ("GET", r"/eventTrackingEvents"),
        ("POST", r"/eventTrackingEvents"),
        # Admin / AI reads: one contact by email (never the bulk list), its tags and automations.
        ("GET", r"/contacts", "email"),
        ("GET", r"/contacts/\d+/contactTags"),
        ("GET", r"/contacts/\d+/contactAutomations"),
        ("GET", r"/tags/\d+"),
        ("GET", r"/lists"),
        ("GET", r"/automations"),
        # Admin / AI write: add one contact to an automation (two-step confirm in the tools).
        ("POST", r"/contactAutomations"),
    )
)

# Event Tracking intake (form-encoded; authenticated by the account id + event key).
TRACK_EVENT_URL = "https://trackcmp.net/event"


class ActiveCampaignError(RuntimeError):
    def __init__(self, path: str, code: str, description: str = "", *, retryable: bool = False) -> None:
        super().__init__(f"ActiveCampaign {path} failed: {code} {description}".strip())
        self.path = path
        self.code = code
        self.retryable = retryable


class ActiveCampaignNotConfigured(RuntimeError):
    """ACTIVECAMPAIGN_B2B_URL or ACTIVECAMPAIGN_B2B_KEY is missing."""


class ActiveCampaignEndpointNotAllowed(RuntimeError):
    """A call outside the allowlist: a programming error, never sent."""


def allowed(method: str, path: str, params: dict[str, Any] | None = None) -> bool:
    return any(
        method == m and pattern.fullmatch(path) and (need is None or bool((params or {}).get(need)))
        for m, pattern, need in _ALLOWED
    )


def parse_tags(raw: str | None) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


class ActiveCampaignClient:
    """Contacts, tags and list subscriptions, limited to ``_ALLOWED``. All calls are idempotent."""

    def __init__(
        self,
        base_url: str | None,
        api_key: str | None,
        *,
        timeout: float = 15.0,
        requests_per_second: float = 4.0,  # AC allows 5 req/s per account
        max_attempts: int = 4,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url or not api_key:
            raise ActiveCampaignNotConfigured("ACTIVECAMPAIGN_B2B_URL / ACTIVECAMPAIGN_B2B_KEY are not configured")
        root = base_url.strip().rstrip("/")
        if root.endswith("/api/3"):
            root = root[: -len("/api/3")]
        self._base = f"{root}/api/3"
        self._key = api_key.strip()
        self._timeout = timeout
        self._limiter = _RateLimiter(requests_per_second)
        self._max_attempts = max_attempts
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._tag_ids: dict[str, str] = {}
        self._field_ids: dict[str, str] | None = None
        self._field_ids_at = 0.0

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout, transport=self._transport)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------ transport

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        method = method.upper()
        if not allowed(method, path, params):
            raise ActiveCampaignEndpointNotAllowed(f"{method} {path} is not an allowed ActiveCampaign endpoint")
        attempt = 0
        while True:
            attempt += 1
            try:
                return await self._once(method, path, params, json)
            except ActiveCampaignError as exc:
                if not exc.retryable or attempt >= self._max_attempts:
                    raise
                error: Exception = exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self._max_attempts:
                    raise ActiveCampaignError(path, "NETWORK", type(exc).__name__, retryable=True) from None
                error = exc
            backoff = min(8.0, 0.5 * 2 ** (attempt - 1)) + random.uniform(0, 0.25)
            logger.warning(
                "activecampaign_retry",
                extra={"path": path, "attempt": attempt, "error": str(error)[:200], "backoff": backoff},
            )
            await asyncio.sleep(backoff)

    async def _once(
        self, method: str, path: str, params: dict[str, Any] | None, body: dict[str, Any] | None
    ) -> Any:
        await self._limiter.wait()
        response = await self._http().request(
            method,
            f"{self._base}{path}",
            params={k: v for k, v in (params or {}).items() if v is not None} or None,
            json=body,
            headers={"Api-Token": self._key, "Accept": "application/json"},
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code == 429 or response.status_code >= 500:
            raise ActiveCampaignError(path, f"HTTP_{response.status_code}", _message(payload), retryable=True)
        if response.status_code >= 400:
            raise ActiveCampaignError(path, f"HTTP_{response.status_code}", _message(payload))
        return payload

    # ------------------------------------------------------------------ operations

    async def sync_contact(
        self,
        email: str,
        *,
        first_name: str | None = None,
        last_name: str | None = None,
        phone: str | None = None,
        fields: dict[str, str] | None = None,
    ) -> str:
        """Create or update the contact by email; returns its id. ``fields`` maps a custom field's
        perstag to its value; perstags that do not exist in the account are skipped."""
        contact: dict[str, Any] = {"email": email.strip()}
        if first_name:
            contact["firstName"] = first_name[:255]
        if last_name:
            contact["lastName"] = last_name[:255]
        if phone:
            contact["phone"] = phone[:64]
        if fields:
            try:
                ids = await self.field_ids(want={k.upper() for k in fields})
            except ActiveCampaignError as exc:  # fields are extra: the contact and tags still go
                logger.warning("activecampaign_fields_unavailable", extra={"error": str(exc)[:200]})
                ids = {}
            values = [{"field": ids[k.upper()], "value": v} for k, v in fields.items() if k.upper() in ids]
            if values:
                contact["fieldValues"] = values
        body = await self.request("POST", "/contact/sync", json={"contact": contact})
        contact_id = ((body or {}).get("contact") or {}).get("id")
        if not contact_id:
            raise ActiveCampaignError("/contact/sync", "NO_ID", "response without a contact id")
        return str(contact_id)

    # ------------------------------------------------------------------ reads (admin / AI tools)

    async def get_contact(self, email: str) -> dict[str, Any] | None:
        """One contact by exact email, or None."""
        email = (email or "").strip().lower()
        if "@" not in email:
            return None
        body = await self.request("GET", "/contacts", params={"email": email})
        for contact in (body or {}).get("contacts") or []:
            if str(contact.get("email", "")).strip().lower() == email:
                return {key: contact.get(key) for key in (
                    "id", "email", "firstName", "lastName", "phone", "cdate", "udate", "deleted")}
        return None

    async def contact_tags(self, contact_id: str) -> list[str]:
        body = await self.request("GET", f"/contacts/{int(contact_id)}/contactTags")
        names: list[str] = []
        for row in (body or {}).get("contactTags") or []:
            tag_id = str(row.get("tag") or "")
            if not tag_id.isdigit():
                continue
            name = next((n for n, i in self._tag_ids.items() if i == tag_id), None)
            if name is None:
                tag = ((await self.request("GET", f"/tags/{tag_id}")) or {}).get("tag") or {}
                name = str(tag.get("tag") or tag_id)
                self._tag_ids.setdefault(name, tag_id)
            names.append(name)
        return sorted(set(names))

    async def contact_automations(self, contact_id: str) -> list[dict[str, Any]]:
        body = await self.request("GET", f"/contacts/{int(contact_id)}/contactAutomations")
        return [
            {"automation_id": str(row.get("automation") or ""), "status": row.get("status"),
             "added_at": row.get("adddate"), "completed_at": row.get("completedate") or None}
            for row in (body or {}).get("contactAutomations") or []
        ]

    async def lists(self, limit: int = 100) -> list[dict[str, Any]]:
        body = await self.request("GET", "/lists", params={"limit": min(max(limit, 1), 100)})
        return [{"id": str(row.get("id")), "name": row.get("name")} for row in (body or {}).get("lists") or []]

    async def automations(self, limit: int = 100) -> list[dict[str, Any]]:
        body = await self.request("GET", "/automations", params={"limit": min(max(limit, 1), 100)})
        return [
            {"id": str(row.get("id")), "name": row.get("name"), "status": row.get("status"),
             "entered": row.get("entered"), "exited": row.get("exited")}
            for row in (body or {}).get("automations") or []
        ]

    async def add_to_automation(self, contact_id: str, automation_id: str) -> str:
        """Add one contact to an automation; returns the contactAutomation id."""
        body = await self.request(
            "POST", "/contactAutomations",
            json={"contactAutomation": {"contact": str(int(contact_id)), "automation": str(int(automation_id))}},
        )
        return str(((body or {}).get("contactAutomation") or {}).get("id") or "")

    async def tag_id(self, name: str) -> str:
        """Id of the contact tag ``name``; created when missing. Cached per process."""
        cached = self._tag_ids.get(name.lower())
        if cached:
            return cached
        body = await self.request("GET", "/tags", params={"search": name, "limit": 100})
        for tag in (body or {}).get("tags") or []:
            if str(tag.get("tag", "")).lower() == name.lower() and tag.get("id"):
                self._tag_ids[name.lower()] = str(tag["id"])
                return str(tag["id"])
        try:
            created = await self.request(
                "POST", "/tags", json={"tag": {"tag": name, "tagType": "contact", "description": "B2B Sales Academy"}}
            )
        except ActiveCampaignError as exc:
            if exc.code != "HTTP_422":  # 422 = it exists already (created concurrently): look it up again
                raise
            body = await self.request("GET", "/tags", params={"search": name, "limit": 100})
            for tag in (body or {}).get("tags") or []:
                if str(tag.get("tag", "")).lower() == name.lower() and tag.get("id"):
                    self._tag_ids[name.lower()] = str(tag["id"])
                    return str(tag["id"])
            raise
        tag_id = ((created or {}).get("tag") or {}).get("id")
        if not tag_id:
            raise ActiveCampaignError("/tags", "NO_ID", "response without a tag id")
        self._tag_ids[name.lower()] = str(tag_id)
        return str(tag_id)

    async def add_tags(self, contact_id: str, names: list[str]) -> list[str]:
        """Tag the contact; a tag it already has counts as done. Returns the names applied."""
        applied = []
        for name in dict.fromkeys(n for n in names if n):
            tag_id = await self.tag_id(name)
            try:
                await self.request("POST", "/contactTags", json={"contactTag": {"contact": contact_id, "tag": tag_id}})
            except ActiveCampaignError as exc:
                if exc.code != "HTTP_422":  # duplicate contact/tag pair
                    raise
            applied.append(name)
        return applied

    async def subscribe(self, contact_id: str, list_id: str) -> None:
        await self.request(
            "POST", "/contactLists", json={"contactList": {"list": str(list_id), "contact": contact_id, "status": 1}}
        )

    async def field_ids(self, *, refresh: bool = False, want: set[str] | None = None) -> dict[str, str]:
        """Custom contact fields by perstag (upper case) -> id. Cached per process; reloaded when a
        wanted perstag is missing and the cache is older than 10 minutes (fields added later by the
        admin setup reach every worker without a restart)."""
        stale = time.monotonic() - self._field_ids_at > 600
        missing = bool(want and self._field_ids is not None and not want <= self._field_ids.keys())
        if self._field_ids is None or refresh or (missing and stale):
            found: dict[str, str] = {}
            offset = 0
            while True:
                body = await self.request("GET", "/fields", params={"limit": 100, "offset": offset})
                page = (body or {}).get("fields") or []
                for f in page:
                    if f.get("perstag") and f.get("id"):
                        found[str(f["perstag"]).upper()] = str(f["id"])
                if len(page) < 100 or offset >= 1000:
                    break
                offset += 100
            self._field_ids = found
            self._field_ids_at = time.monotonic()
        return self._field_ids

    async def track_event(self, *, account_id: str, event_key: str, email: str, event: str, data: str = "") -> None:
        """Send one custom event for the contact (Event Tracking must be on in the account).

        The event key is a secret: it never appears in logs or exceptions."""
        form = {
            "actid": str(account_id),
            "key": event_key,
            "event": event,
            "eventdata": data,
            "visit": _json.dumps({"email": email.strip()}),
        }
        attempt = 0
        while True:
            attempt += 1
            await self._limiter.wait()
            try:
                response = await self._http().post(TRACK_EVENT_URL, data=form)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self._max_attempts:
                    raise ActiveCampaignError("/event", "NETWORK", type(exc).__name__, retryable=True) from None
            else:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                retryable = response.status_code == 429 or response.status_code >= 500
                if response.status_code < 400 and isinstance(payload, dict) and str(payload.get("success")) == "1":
                    return
                error = ActiveCampaignError("/event", f"HTTP_{response.status_code}", _message(payload), retryable=retryable)
                if not retryable or attempt >= self._max_attempts:
                    raise error
            await asyncio.sleep(min(8.0, 0.5 * 2 ** (attempt - 1)) + random.uniform(0, 0.25))

    async def ensure_marketing_setup(
        self, *, fields: list[tuple[str, str, str]], events: list[str], enable_event_tracking: bool
    ) -> dict[str, Any]:
        """Idempotent account setup for the B2B automations: custom fields (perstag, title, type)
        visible on every list, Event Tracking on, and the event names registered."""
        report: dict[str, Any] = {"fields_created": [], "events_created": [], "event_tracking": None}
        existing = await self.field_ids(refresh=True)
        for perstag, title, field_type in fields:
            if perstag.upper() in existing:
                continue
            body = await self.request(
                "POST", "/fields", json={"field": {"type": field_type, "title": title, "perstag": perstag, "visible": 1}}
            )
            field_id = ((body or {}).get("field") or {}).get("id")
            if not field_id:
                raise ActiveCampaignError("/fields", "NO_ID", "response without a field id")
            await self.request("POST", "/fieldRels", json={"fieldRel": {"field": str(field_id), "relid": 0}})
            existing[perstag.upper()] = str(field_id)
            report["fields_created"].append(perstag)
        status = await self.request("GET", "/eventTracking")
        enabled = bool(((status or {}).get("eventTracking") or {}).get("enabled"))
        if not enabled and enable_event_tracking:
            await self.request("PUT", "/eventTracking", json={"eventTracking": {"enabled": True}})
            enabled = True
        report["event_tracking"] = enabled
        if enabled:
            body = await self.request("GET", "/eventTrackingEvents", params={"limit": 100})
            known = {str(e.get("name") or "").lower() for e in (body or {}).get("eventTrackingEvents") or []}
            for name in events:
                if name.lower() in known:
                    continue
                try:
                    await self.request("POST", "/eventTrackingEvents", json={"eventTrackingEvent": {"name": name}})
                except ActiveCampaignError as exc:
                    if exc.code != "HTTP_422":  # already exists
                        raise
                report["events_created"].append(name)
        return report


def _message(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    parts = [str(body.get(key)) for key in ("message", "error") if body.get(key) not in (None, "")]
    errors = body.get("errors")
    if isinstance(errors, list):
        parts.extend(str(err.get("title") or err.get("detail") or err)[:120] for err in errors[:3] if err)
    return " ".join(parts)[:300]


_clients: dict[tuple[str, str], ActiveCampaignClient] = {}


def get_activecampaign_client(settings) -> ActiveCampaignClient:
    """One client per (url, key) per process; a rotated key replaces the old client."""
    url = settings.activecampaign_b2b_url
    key = settings.activecampaign_b2b_key
    if not url or not key:
        raise ActiveCampaignNotConfigured("ACTIVECAMPAIGN_B2B_URL / ACTIVECAMPAIGN_B2B_KEY are not configured")
    cache_key = (url, key)
    client = _clients.get(cache_key)
    if client is None:
        client = ActiveCampaignClient(url, key)
        _clients.clear()
        _clients[cache_key] = client
    return client


async def sync_b2b_contact(
    settings,
    *,
    email: str | None,
    full_name: str | None = None,
    phone: str | None = None,
    tags: list[str],
    subscribe: bool = False,
    list_id: str | None = None,
    fields: dict[str, str] | None = None,
    event: str | None = None,
    event_data: str = "",
    client: ActiveCampaignClient | None = None,
) -> str:
    """Upsert the contact (with ``fields``) and apply ``tags`` (plus the list when ``subscribe``:
    ``list_id``, else the B2B list); then send ``event`` when Event Tracking is configured (account id + event key).

    Returns a short outcome for step logs. Raises ``ActiveCampaignError`` /
    ``ActiveCampaignNotConfigured``; callers treat those as best-effort warnings."""
    if not email:
        return "skipped:no_email"
    from app.modules.integrations.domain.conventions import split_full_name

    client = client or get_activecampaign_client(settings)
    first, last = split_full_name(full_name or "")
    contact_id = await client.sync_contact(email, first_name=first, last_name=last, phone=phone, fields=fields)
    applied = await client.add_tags(contact_id, tags)
    target_list = list_id or settings.activecampaign_b2b_list_id
    if subscribe and target_list:
        await client.subscribe(contact_id, str(target_list))
    outcome = f"contact:{contact_id};tags:{len(applied)}"
    account_id = getattr(settings, "activecampaign_b2b_account_id", None)
    event_key = getattr(settings, "activecampaign_b2b_event_key", None)
    if event and account_id and event_key:
        try:
            await client.track_event(account_id=account_id, event_key=event_key, email=email, event=event, data=event_data)
            outcome += f";event:{event}"
        except ActiveCampaignError as exc:  # the evt:* tag already carries the milestone
            logger.warning("activecampaign_event_failed", extra={"event": event, "error": str(exc)[:200]})
    return outcome
