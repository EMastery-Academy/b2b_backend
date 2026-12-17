"""Async SendPulse REST client for the WhatsApp bot (approved templates only).

The bot is shared with other company pipelines (its webhook feeds noqta-chat), so this
client can reach only an explicit allowlist of endpoints: read bots/templates/contacts/
messages, send an approved template, add a tag, submit a template for approval, delete one
template by id, and add an email to a mailing list. It cannot run flows, pause automation,
change variables, delete contacts or tags, or touch bot settings/webhooks — any other path raises
before a request is made. Which templates may be deleted (only ours, never another campaign's) is
decided in ``sales/application/whatsapp_templates.py``.

The API key is a bearer credential: it never appears in logs or exceptions.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import Any

import httpx

from app.modules.integrations.infrastructure.bitrix.client import _RateLimiter

logger = logging.getLogger("app.crm.sendpulse")

BASE_URL = "https://api.sendpulse.com"

# (method, path pattern). Nothing else is ever called.
_ALLOWED: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (method, re.compile(pattern))
    for method, pattern in (
        ("GET", r"/whatsapp/bots"),
        ("GET", r"/whatsapp/templates"),
        ("GET", r"/whatsapp/account"),
        ("GET", r"/whatsapp/contacts/getByPhone"),
        ("GET", r"/whatsapp/chats/messages"),
        ("POST", r"/whatsapp/contacts/sendTemplateByPhone"),
        ("POST", r"/whatsapp/contacts/setTag"),
        ("POST", r"/whatsapp/templates"),
        ("DELETE", r"/whatsapp/templates/[A-Za-z0-9_-]+"),
        ("POST", r"/addressbooks/\d+/emails"),
        ("POST", r"/smtp/emails"),
        ("GET", r"/senders"),
        ("GET", r"/user/balance/detail"),
    )
)


class SendPulseError(RuntimeError):
    def __init__(self, path: str, code: str, description: str = "", *, retryable: bool = False) -> None:
        super().__init__(f"SendPulse {path} failed: {code} {description}".strip())
        self.path = path
        self.code = code
        self.retryable = retryable


class SendPulseNotConfigured(RuntimeError):
    """SEND_PULSE_API_KEY or CRM_SENDPULSE_BOT_ID is missing."""


class SendPulseEndpointNotAllowed(RuntimeError):
    """A call outside the allowlist: a programming error, never sent."""


def allowed(method: str, path: str) -> bool:
    return any(method == m and pattern.fullmatch(path) for m, pattern in _ALLOWED)


def normalize_phone(raw: str | None, *, default_country: str = "966") -> str | None:
    """Digits in international form, e.g. ``01023154225`` -> ``201023154225``,
    ``0551234567`` -> ``966551234567``, ``+966 55 123 4567`` -> ``966551234567``."""
    if not raw:
        return None
    text = raw.strip()
    digits = re.sub(r"\D", "", text)
    if not digits:
        return None
    if text.startswith("+"):
        return digits if len(digits) >= 8 else None
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("01") and len(digits) == 11:  # Egyptian mobile
        digits = "20" + digits[1:]
    elif digits.startswith("05") and len(digits) == 10:  # Saudi mobile
        digits = "966" + digits[1:]
    elif digits.startswith("5") and len(digits) == 9:
        digits = "966" + digits
    elif digits.startswith("0"):
        digits = default_country + digits[1:]
    return digits if len(digits) >= 8 else None


class SendPulseClient:
    """WhatsApp bot + SMTP email + mailing lists, limited to ``_ALLOWED``."""

    def __init__(
        self,
        api_key: str | None,
        *,
        bot_id: str | None,
        base_url: str = BASE_URL,
        timeout: float = 20.0,
        requests_per_second: float = 5.0,
        max_attempts: int = 4,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise SendPulseNotConfigured("SEND_PULSE_API_KEY is not configured")
        if not bot_id:
            raise SendPulseNotConfigured("CRM_SENDPULSE_BOT_ID is not configured")
        token = api_key.strip()
        self._auth = token if token.lower().startswith("bearer ") else f"Bearer {token}"
        self.bot_id = bot_id
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._limiter = _RateLimiter(requests_per_second)
        self._max_attempts = max_attempts
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._templates: tuple[float, dict[tuple[str, str], dict[str, Any]]] | None = None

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
        retry: bool = True,
    ) -> Any:
        """``retry=False`` for sends: a timeout may already have delivered the message.

        A 429 is always retried (the request was rejected before doing anything)."""
        method = method.upper()
        if not allowed(method, path):
            raise SendPulseEndpointNotAllowed(f"{method} {path} is not an allowed SendPulse endpoint")
        attempt = 0
        while True:
            attempt += 1
            try:
                return await self._once(method, path, params, json)
            except SendPulseError as exc:
                throttled = exc.code == "HTTP_429"
                if not (exc.retryable and (retry or throttled)) or attempt >= self._max_attempts:
                    raise
                error: Exception = exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if not retry or attempt >= self._max_attempts:
                    raise SendPulseError(path, "NETWORK", type(exc).__name__, retryable=retry) from None
                error = exc
            backoff = min(8.0, 0.5 * 2 ** (attempt - 1)) + random.uniform(0, 0.25)
            logger.warning(
                "sendpulse_retry", extra={"path": path, "attempt": attempt, "error": str(error)[:200], "backoff": backoff}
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
            headers={"Authorization": self._auth, "Accept": "application/json"},
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code == 429 or response.status_code >= 500:
            raise SendPulseError(path, f"HTTP_{response.status_code}", _message(payload), retryable=True)
        if response.status_code >= 400:
            raise SendPulseError(path, f"HTTP_{response.status_code}", _message(payload))
        if isinstance(payload, dict) and payload.get("success") is False:
            raise SendPulseError(path, "FAILED", _message(payload))
        return payload

    # ------------------------------------------------------------------ reads

    async def bots(self) -> list[dict[str, Any]]:
        return _data_list(await self.request("GET", "/whatsapp/bots"))

    async def account(self) -> dict[str, Any]:
        body = await self.request("GET", "/whatsapp/account")
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, dict) else {}

    async def templates(self) -> list[dict[str, Any]]:
        return _data_list(await self.request("GET", "/whatsapp/templates", params={"bot_id": self.bot_id}))

    async def templates_by_key(
        self, *, refresh: bool = False, max_age: float = 600.0
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Templates by (name, language), cached ``max_age`` seconds (statuses change slowly)."""
        if self._templates and not refresh and time.monotonic() - self._templates[0] < max_age:
            return self._templates[1]
        by_key = {(str(row.get("name")), str(row.get("language") or "")): row for row in await self.templates()}
        self._templates = (time.monotonic(), by_key)
        return by_key

    async def contact_by_phone(self, phone: str) -> dict[str, Any] | None:
        try:
            body = await self.request(
                "GET", "/whatsapp/contacts/getByPhone", params={"phone": phone, "bot_id": self.bot_id}
            )
        except SendPulseError as exc:
            if exc.code in {"HTTP_404", "HTTP_400", "HTTP_422", "FAILED"}:
                return None
            raise
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, list):
            data = data[0] if data else None
        return data if isinstance(data, dict) and data.get("id") else None

    async def messages(self, contact_id: str, *, size: int = 20) -> list[dict[str, Any]]:
        return _data_list(
            await self.request(
                "GET", "/whatsapp/chats/messages", params={"contact_id": contact_id, "size": size, "order": "desc"}
            )
        )

    # ------------------------------------------------------------------ writes

    async def send_template(
        self, *, phone: str, name: str, language: str, components: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Send one approved template; never retried. Returns the sent message object."""
        body = await self.request(
            "POST",
            "/whatsapp/contacts/sendTemplateByPhone",
            json={
                "bot_id": self.bot_id,
                "phone": phone,
                "template": {"name": name, "language": {"code": language}, "components": components},
            },
            retry=False,
        )
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not data:
            # HTTP 200 + data:false = not sent (balance, WhatsApp error, internal error).
            raise SendPulseError("/whatsapp/contacts/sendTemplateByPhone", "NOT_SENT", _message(body))
        return data

    async def add_tags(self, contact_id: str, tags: list[str]) -> None:
        await self.request("POST", "/whatsapp/contacts/setTag", json={"contact_id": contact_id, "tags": tags})

    async def create_template(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = await self.request("POST", "/whatsapp/templates", json={"bot_id": self.bot_id, **payload}, retry=False)
        self._templates = None  # the new template shows up on the next read
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, dict) else {"response": body}

    async def delete_template(self, template_id: str) -> None:
        """Delete one template from the bot and Meta. Already gone counts as deleted.

        The answer alone is not trusted: SendPulse has said ``data: false`` (and may time out) for a
        template it did delete, so anything but a clear yes is settled by reading the list again."""
        path = f"/whatsapp/templates/{template_id}"
        try:
            body = await self.request("DELETE", path, params={"bot_id": self.bot_id})
            if not (isinstance(body, dict) and body.get("data") is False):
                return
            problem = SendPulseError(path, "NOT_DELETED", _message(body))
        except SendPulseError as exc:
            if exc.code == "HTTP_404":
                return
            problem = exc
        finally:
            self._templates = None
        try:
            left = next((row for row in await self.templates() if str(row.get("id")) == template_id), None)
        except SendPulseError:
            raise problem from None
        if left is not None and str(left.get("status") or "").upper() not in {"DELETED", "PENDING_DELETION"}:
            raise problem
        logger.info("sendpulse_template_deleted_despite_answer", extra={"path": path, "error": str(problem)[:200]})

    async def senders(self) -> list[dict[str, Any]]:
        """Sender addresses: email, name, status, is_allowed_for_smtp."""
        body = await self.request("GET", "/senders")
        rows = body if isinstance(body, list) else (body.get("data") if isinstance(body, dict) else None) or []
        return [row for row in rows if isinstance(row, dict)]

    async def smtp_activated(self) -> bool:
        """The SMTP (transactional email) service is active on the account."""
        body = await self.request("GET", "/user/balance/detail")
        return bool(isinstance(body, dict) and body.get("smtp"))

    async def send_email(
        self,
        *,
        to_email: str,
        to_name: str | None,
        from_email: str,
        from_name: str | None,
        subject: str,
        html: str,
        text: str,
        reply_to: str | None = None,
    ) -> str:
        """One transactional email through the SendPulse SMTP service; never retried
        (a timeout may already have sent it). Returns the SendPulse email id."""
        import base64

        email: dict[str, Any] = {
            "subject": subject,
            "html": base64.b64encode(html.encode("utf-8")).decode("ascii"),
            "text": text,
            "from": {"name": from_name or from_email, "email": from_email},
            "to": [{"name": to_name or to_email, "email": to_email}],
        }
        if reply_to:
            email["reply_to"] = {"name": reply_to, "email": reply_to}
        body = await self.request("POST", "/smtp/emails", json={"email": email}, retry=False)
        if not isinstance(body, dict) or body.get("result") is not True:
            raise SendPulseError("/smtp/emails", "NOT_SENT", _message(body))
        return str(body.get("id") or "sent")

    async def add_to_mailing_list(self, book_id: int, *, email: str, name: str | None = None) -> None:
        entry: dict[str, Any] = {"email": email}
        if name:
            entry["variables"] = {"name": name}
        await self.request("POST", f"/addressbooks/{int(book_id)}/emails", json={"emails": [entry]})


def _data_list(body: Any) -> list[dict[str, Any]]:
    data = body.get("data") if isinstance(body, dict) else body
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _message(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    parts = [str(body.get(key)) for key in ("message", "error_code") if body.get(key) not in (None, "")]
    errors = body.get("errors")
    if isinstance(errors, dict):
        parts.append("; ".join(f"{k}: {v}" for k, v in list(errors.items())[:5]))
    return " ".join(parts)[:300]


_clients: dict[tuple[str, str], SendPulseClient] = {}


def get_sendpulse_client(settings) -> SendPulseClient:
    """One client per (key, bot) per process."""
    api_key = settings.send_pulse_api_key
    bot_id = settings.crm_sendpulse_bot_id
    if not api_key or not bot_id:
        raise SendPulseNotConfigured("SEND_PULSE_API_KEY / CRM_SENDPULSE_BOT_ID are not configured")
    key = (api_key, bot_id)
    client = _clients.get(key)
    if client is None:
        client = SendPulseClient(api_key, bot_id=bot_id)
        _clients.clear()  # a rotated key replaces the old client
        _clients[key] = client
    return client
