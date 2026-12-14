"""What `/mcp` offers on tokens and connections, derived from the registered tools."""

from __future__ import annotations

import hashlib
import hmac

from app.core.config import Settings

_DEFAULT_CONFIRM_SECRET = "development-b2b-mcp-confirm-secret"


def _toolkit():  # type: ignore[no-untyped-def]
    from app.ai.toolkit import TOOLKIT

    return TOOLKIT


def offered_scopes() -> tuple[str, ...]:
    """Every scope at least one tool needs (the dashboard never offers a scope no tool uses)."""
    return tuple(sorted({scope for item in _toolkit().values() for scope in item.scopes}))


def tool_groups() -> tuple[str, ...]:
    return tuple(sorted({item.group for item in _toolkit().values() if item.group}))


def confirm_secret(settings: Settings) -> str:
    """Signs confirm tokens and OAuth client secrets; derived from the JWT secret when left at the default."""
    configured = settings.b2b_mcp_confirm_secret
    if configured and configured != _DEFAULT_CONFIRM_SECRET:
        return configured
    jwt_secret = settings.identity_jwt_secret or ""
    if not jwt_secret:
        return _DEFAULT_CONFIRM_SECRET
    return hmac.new(jwt_secret.encode(), b"b2b-mcp-confirm", hashlib.sha256).hexdigest()


def connection_url(settings: Settings) -> str:
    return settings.api_public_base_url.rstrip("/") + "/mcp"


__all__ = ["confirm_secret", "connection_url", "offered_scopes", "tool_groups"]
