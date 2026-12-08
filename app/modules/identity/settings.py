"""Admin identity (users, scopes, JWT) and service API keys."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings


class IdentitySettings(BaseSettings):
    # HS256 secret for admin access tokens (>= 32 chars). Required outside development.
    identity_jwt_secret: str | None = Field(default=None, validation_alias="IDENTITY_JWT_SECRET")
    identity_token_issuer: str = "https://api.b2b.emasteryacademy.com/"
    identity_token_audience: str = "mastery-b2b-admin"
    identity_access_token_minutes: int = Field(default=15, gt=0)
    identity_refresh_token_days: int = Field(default=7, gt=0)
    identity_password_pbkdf2_iterations: int = Field(default=210000, gt=0)
    # Development only: a static admin bearer token with every scope. Refused elsewhere.
    identity_dev_token: str | None = None
