"""Encryption of third-party tokens stored in the database (Fernet: AES-128-CBC + HMAC)."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.errors import IntegrationUnavailableError


class TokenCipher:
    """``key``: one Fernet key, or several separated by commas (the first encrypts, all decrypt),
    so a key can be rotated without reconnecting every account."""

    def __init__(self, key: str | None) -> None:
        keys = [part.strip() for part in (key or "").split(",") if part.strip()]
        if not keys:
            raise IntegrationUnavailableError("GOOGLE_TOKEN_KEY is not set")
        try:
            self._fernet = MultiFernet([Fernet(item) for item in keys])
        except ValueError:
            raise IntegrationUnavailableError("GOOGLE_TOKEN_KEY is not a valid Fernet key") from None

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        try:
            return self._fernet.decrypt(value.encode()).decode()
        except InvalidToken:
            raise IntegrationUnavailableError("a stored token cannot be decrypted with GOOGLE_TOKEN_KEY") from None
