from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from app.modules.identity.domain.models import AdminUser, AdminUserRecord, ApiKey, Session


class FakeIdentityRepository:
    def __init__(self) -> None:
        self.users: dict[UUID, AdminUserRecord] = {}
        self.sessions: dict[UUID, Session] = {}
        self.keys: dict[UUID, tuple[ApiKey, str]] = {}
        self.audit: list[dict[str, Any]] = []

    async def get_user_by_email(self, email):
        return next((r for r in self.users.values() if r.user.email == email), None)

    async def get_user(self, admin_user_id):
        record = self.users.get(admin_user_id)
        return record.user if record else None

    async def list_users(self):
        return [r.user for r in self.users.values()]

    async def create_user(self, *, email, full_name, password_hash, scopes):
        user = AdminUser(uuid4(), email, full_name, "active", scopes)
        self.users[user.admin_user_id] = AdminUserRecord(user, password_hash)
        return user

    async def update_user(self, admin_user_id, *, full_name=None, status=None, scopes=None, password_hash=None):
        record = self.users.get(admin_user_id)
        if record is None:
            return None
        user = record.user
        user = replace(
            user,
            full_name=full_name if full_name is not None else user.full_name,
            status=status or user.status,
            scopes=scopes if scopes is not None else user.scopes,
        )
        self.users[admin_user_id] = AdminUserRecord(user, password_hash or record.password_hash)
        return user

    async def touch_login(self, admin_user_id):
        return None

    async def create_session(self, *, admin_user_id, refresh_hash, expires_at):
        session = Session(uuid4(), admin_user_id, refresh_hash, expires_at)
        self.sessions[session.session_id] = session
        return session.session_id

    async def get_session(self, session_id):
        return self.sessions.get(session_id)

    async def get_session_by_refresh(self, refresh_hash):
        return next((s for s in self.sessions.values() if s.refresh_hash == refresh_hash), None)

    async def rotate_session(self, session_id, *, refresh_hash, expires_at):
        self.sessions[session_id] = replace(self.sessions[session_id], refresh_hash=refresh_hash, expires_at=expires_at)

    async def revoke_session(self, session_id):
        if session_id in self.sessions:
            self.sessions[session_id] = replace(self.sessions[session_id], revoked_at=datetime.now())

    async def create_api_key(self, *, name, prefix, key_hash, scopes, created_by):
        key = ApiKey(uuid4(), name, prefix, scopes)
        self.keys[key.api_key_id] = (key, key_hash)
        return key

    async def get_api_key_by_prefix(self, prefix):
        return next((v for v in self.keys.values() if v[0].prefix == prefix), None)

    async def list_api_keys(self):
        return [k for k, _ in self.keys.values()]

    async def revoke_api_key(self, api_key_id):
        if api_key_id not in self.keys:
            return False
        key, key_hash = self.keys[api_key_id]
        self.keys[api_key_id] = (replace(key, revoked_at=datetime.now()), key_hash)
        return True

    async def touch_api_key(self, api_key_id):
        return None

    async def record_audit(self, **row):
        self.audit.append(row)

    async def list_audit(self, *, limit, entity_type):
        return self.audit[:limit]
