"""Admin access tokens (HS256 JWT), refresh tokens and API-key secrets.

The access token carries only the admin id and session id; scopes are read from the
database on every request so a role change takes effect at once.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import jwt

from app.core.config import Settings
from app.modules.identity.domain.models import IdentityConfigurationError, InvalidTokenError

# Development-only fallback, one per process. Outside development the secret is required.
_DEVELOPMENT_SECRET = secrets.token_urlsafe(32)
API_KEY_PREFIX = "mb2b"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TokenService:
    algorithm = "HS256"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        secret = settings.identity_jwt_secret
        if not secret:
            if not settings.is_development:
                raise IdentityConfigurationError("IDENTITY_JWT_SECRET is required")
            secret = _DEVELOPMENT_SECRET
        if len(secret.encode("utf-8")) < 32:
            raise IdentityConfigurationError("IDENTITY_JWT_SECRET must be at least 32 bytes")
        self._secret = secret.encode("utf-8")

    @property
    def access_expires_in_seconds(self) -> int:
        return self._settings.identity_access_token_minutes * 60

    def issue_access_token(self, *, admin_user_id: UUID, session_id: UUID) -> tuple[str, datetime]:
        now = utcnow()
        expires_at = now + timedelta(minutes=self._settings.identity_access_token_minutes)
        payload: dict[str, Any] = {
            "sub": str(admin_user_id),
            "sid": str(session_id),
            "jti": str(uuid4()),
            "iat": now,
            "nbf": now,
            "exp": expires_at,
            "iss": self._settings.identity_token_issuer,
            "aud": self._settings.identity_token_audience,
        }
        return jwt.encode(payload, self._secret, algorithm=self.algorithm), expires_at

    def verify_access_token(self, token: str) -> tuple[UUID, UUID]:
        """Return (admin_user_id, session_id)."""
        try:
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=[self.algorithm],
                audience=self._settings.identity_token_audience,
                issuer=self._settings.identity_token_issuer,
                options={"require": ["sub", "sid", "exp", "iat", "jti"]},
            )
            return UUID(payload["sub"]), UUID(payload["sid"])
        except (jwt.PyJWTError, ValueError) as exc:
            raise InvalidTokenError("Invalid access token") from exc

    def issue_refresh_token(self) -> tuple[str, str, datetime]:
        token = secrets.token_urlsafe(48)
        expires_at = utcnow() + timedelta(days=self._settings.identity_refresh_token_days)
        return token, self.hash_secret(token), expires_at

    def issue_api_key(self) -> tuple[str, str, str]:
        """Return (full key shown once, prefix, hash). Format: mb2b_<prefix>_<secret>."""
        prefix = secrets.token_hex(4)
        secret = secrets.token_urlsafe(32)
        key = f"{API_KEY_PREFIX}_{prefix}_{secret}"
        return key, prefix, self.hash_secret(key)

    @staticmethod
    def api_key_prefix(key: str) -> str | None:
        parts = key.split("_", 2)
        if len(parts) != 3 or parts[0] != API_KEY_PREFIX or len(parts[1]) != 8:
            return None
        return parts[1]

    def hash_secret(self, value: str) -> str:
        return hmac.new(self._secret, value.encode("utf-8"), hashlib.sha256).hexdigest()

    def secrets_match(self, value: str, expected_hash: str) -> bool:
        return hmac.compare_digest(self.hash_secret(value), expected_hash)
