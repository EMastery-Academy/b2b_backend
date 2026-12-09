"""Signed unsubscribe links for the Sales Academy marketing emails (pure, no I/O).

Token = base64url(email) + "." + HMAC-SHA256(secret, email)[:32 hex]. Stateless: the link works
without a DB lookup, cannot be forged for another address, and never expires (an unsubscribe
link must keep working).
"""

from __future__ import annotations

import base64
import hashlib
import hmac

MIN_SECRET_LENGTH = 32


def _sig(secret: str, email: str) -> str:
    return hmac.new(secret.encode(), email.encode(), hashlib.sha256).hexdigest()[:32]


def make_token(secret: str, email: str) -> str:
    normalized = email.strip().lower()
    encoded = base64.urlsafe_b64encode(normalized.encode()).decode().rstrip("=")
    return f"{encoded}.{_sig(secret, normalized)}"


def read_token(secret: str, token: str) -> str | None:
    """The email the token was made for, or None when it is malformed or forged."""
    encoded, _, signature = (token or "").strip().partition(".")
    if not encoded or not signature:
        return None
    try:
        email = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    if "@" not in email or not hmac.compare_digest(signature, _sig(secret, email)):
        return None
    return email


def unsubscribe_url(api_base: str, secret: str | None, email: str | None) -> str | None:
    if not secret or len(secret) < MIN_SECRET_LENGTH or not email:
        return None
    return f"{api_base.rstrip('/')}/api/v1/crm/unsubscribe?t={make_token(secret, email)}"


# ------------------------------------------------------------------ tracked clicks (marketing emails)


def make_click_token(secret: str, email_key: str, url: str, template: str) -> str:
    """Signed redirect token: who clicked (email key), where to (url), from which email."""
    import json

    body = json.dumps({"k": email_key, "u": url, "t": template}, separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return encoded + "." + _sig(secret, "click:" + body)


def read_click_token(secret: str, token: str) -> dict | None:
    """{"k", "u", "t"} when the token is ours, else None (never redirect on a forged link)."""
    import json

    encoded, _, signature = (token or "").strip().partition(".")
    if not encoded or not signature:
        return None
    try:
        body = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not hmac.compare_digest(signature, _sig(secret, "click:" + body)):
        return None
    if not isinstance(data, dict) or not str(data.get("u") or "").startswith("https://"):
        return None
    return data


def click_url(api_base: str, secret: str | None, email_key: str, url: str | None, template: str) -> str | None:
    """The tracked link for ``url``; the plain ``url`` when no secret is configured."""
    if not url:
        return None
    if not secret or len(secret) < MIN_SECRET_LENGTH or not url.startswith("https://"):
        return url
    return f"{api_base.rstrip('/')}/api/v1/crm/r?t={make_click_token(secret, email_key, url, template)}"
