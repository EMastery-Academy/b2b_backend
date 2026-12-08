from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=512)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=16, max_length=512)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    refresh_token: str
    refresh_expires_at: datetime


class AdminResponse(BaseModel):
    admin_user_id: UUID
    email: str
    full_name: str | None
    status: str
    scopes: list[str]


class CreateAdminRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    full_name: str | None = Field(default=None, max_length=200)
    password: str = Field(min_length=1, max_length=512)
    scopes: list[str] = Field(default_factory=list)


class UpdateAdminRequest(BaseModel):
    full_name: str | None = Field(default=None, max_length=200)
    status: str | None = None
    scopes: list[str] | None = None
    password: str | None = Field(default=None, max_length=512)


class CreateApiKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    scopes: list[str] = Field(min_length=1)


class ApiKeyResponse(BaseModel):
    api_key_id: UUID
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None


class CreatedApiKeyResponse(ApiKeyResponse):
    # Shown once; only a hash is stored.
    key: str
