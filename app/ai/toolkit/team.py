"""Team (`/admin/identity/*`): dashboard users, their scopes, API keys and the audit log.

Same handlers and scope as the dashboard (`identity:admin`; the audit log also opens to `audit:read`).
Rules on top of REST, because a model is acting:
- **No secrets, ever.** Passwords and API key secrets are never accepted or returned. An invited user
  gets a random password nobody sees and sets their own from the dashboard (reset / admin edit).
  API keys are created in the dashboard only (their secret is shown once, to a human).
- **Never beyond what you hold.** Granting a scope the calling admin does not hold is refused.
- Every grant or access change (invite, scopes/status change, key revoke) is DESTRUCTIVE and two steps,
  and the token is bound to the target's current state. An admin cannot change their own access here.
"""

from __future__ import annotations

import secrets
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from app.ai.toolkit._routes import call, dump, fingerprint
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import AUDIT_READ, IDENTITY_ADMIN, KNOWN_SCOPES, scope_grants

ADMIN = (IDENTITY_ADMIN,)
AUDIT = (AUDIT_READ, IDENTITY_ADMIN)


def _r():  # type: ignore[no-untyped-def]
    from app.modules.identity.presentation import router

    return router


def _audit(ctx: ToolContext) -> Any:
    from app.modules.identity.application.services import AuditService
    from app.modules.identity.infrastructure.repositories import SQLIdentityRepository

    return AuditService(SQLIdentityRepository(ctx.session))


def _service(ctx: ToolContext) -> Any:
    from app.modules.identity.application.passwords import PasswordHasher
    from app.modules.identity.application.services import IdentityService
    from app.modules.identity.application.tokens import TokenService
    from app.modules.identity.domain.models import IdentityConfigurationError
    from app.modules.identity.infrastructure.repositories import SQLIdentityRepository

    settings = get_settings()
    try:
        tokens = TokenService(settings)
    except IdentityConfigurationError as exc:
        raise ToolError("unavailable", str(exc)) from exc
    return IdentityService(SQLIdentityRepository(ctx.session), tokens,
                           PasswordHasher(settings.identity_password_pbkdf2_iterations))


def check_grantable(ctx: ToolContext, scopes: list[str]) -> list[str]:
    """Known scopes only, and only ones the calling admin holds themselves."""
    unknown = sorted(set(scopes) - set(KNOWN_SCOPES))
    if unknown:
        raise ToolError("invalid_input", f"Unknown scopes: {', '.join(unknown)}")
    held = ctx.effective_admin().scopes
    beyond = sorted(scope for scope in set(scopes) if not scope_grants(held, scope))
    if beyond:
        raise ToolError("forbidden", f"You cannot grant scopes you do not hold: {', '.join(beyond)}")
    return sorted(set(scopes))


async def _user(ctx: ToolContext, admin_user_id: UUID) -> Any:
    for user in await _service(ctx).list_users():
        if user.admin_user_id == admin_user_id:
            return user
    raise ToolError("not_found", "User not found")


# ------------------------------------------------------------------ reads


class NoIn(Input):
    pass


@tool("team.users", title="Dashboard users", scopes=ADMIN)
async def users(ctx: ToolContext, data: NoIn) -> list[dict[str, Any]]:
    """Dashboard users: id, email, name, status (active / disabled) and scopes. Never passwords."""
    return dump(await call(_r().list_users(_a=ctx.user, service=_service(ctx))))


@tool("team.scopes", title="Known scopes", scopes=ADMIN)
async def scopes(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Every scope a user can hold, and which of them you hold (you can grant only those)."""
    known = sorted(KNOWN_SCOPES)
    return {"scopes": known, "grantable": [s for s in known if scope_grants(ctx.effective_admin().scopes, s)]}


@tool("team.api_keys", title="API keys", scopes=ADMIN)
async def api_keys(ctx: ToolContext, data: NoIn) -> list[dict[str, Any]]:
    """API keys: name, prefix, scopes, created / last used / revoked. Key secrets are never shown; create
    keys in the dashboard (Team → API keys)."""
    return dump(await call(_r().list_api_keys(_a=ctx.user, service=_service(ctx))))


class AuditIn(Input):
    limit: int = Field(default=100, ge=1, le=500)
    entity_type: str | None = Field(default=None, max_length=60)


@tool("team.audit", title="Audit log", scopes=AUDIT)
async def audit_log(ctx: ToolContext, data: AuditIn) -> list[dict[str, Any]]:
    """Who changed what (humans and AI), newest first, optionally for one entity type."""
    return await call(_r().list_audit(limit=data.limit, entity_type=data.entity_type, _a=ctx.user,
                                      audit=_audit(ctx)))


# ------------------------------------------------------------------ changes (two steps)


class InviteIn(Input):
    email: str = Field(min_length=3, max_length=320)
    full_name: str | None = Field(default=None, max_length=200)
    scopes: list[str] = Field(default_factory=list, max_length=60)
    dry_run: bool = True
    confirm_token: str | None = None


@tool("team.invite", title="Add a dashboard user", scopes=ADMIN, risk=Risk.DESTRUCTIVE)
async def invite(ctx: ToolContext, data: InviteIn) -> dict[str, Any]:
    """Add a dashboard user with these scopes (only ones you hold). Their password is random and never
    shown: they set their own from the dashboard. Two steps: dry run, then confirm."""
    granted = check_grantable(ctx, data.scopes)
    email = data.email.strip().lower()
    target = f"admin_user:new:{email}"
    revision = fingerprint(email, *granted)
    if data.dry_run:
        if any(user.email == email for user in await _service(ctx).list_users()):
            raise ToolError("conflict", "A user with this email exists: use team.update")
        return {"dry_run": True, "email": email, "full_name": data.full_name, "scopes": granted,
                "confirm_token": ctx.confirm_token(target, revision)}
    ctx.check_confirm(data.confirm_token, target, revision)
    r = _r()
    body = r.CreateAdminRequest(email=email, full_name=data.full_name, password=secrets.token_urlsafe(32),
                                scopes=granted)
    out = await call(r.create_user(body=body, admin=ctx.user, service=_service(ctx), audit=_audit(ctx)))
    ctx.record("identity.user.create", "admin_user", out.admin_user_id, None, {"email": email, "scopes": granted})
    return {**dump(out), "next": "The user sets their password from the dashboard (forgot password / admin edit)."}


class UpdateIn(Input):
    admin_user_id: UUID
    full_name: str | None = Field(default=None, max_length=200)
    status: Literal["active", "disabled"] | None = None
    scopes: list[str] | None = Field(default=None, max_length=60, description="The full new scope list")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("team.update", title="Change a user's access", scopes=ADMIN, risk=Risk.DESTRUCTIVE)
async def update(ctx: ToolContext, data: UpdateIn) -> dict[str, Any]:
    """Change a user's name, status (active / disabled) or scopes (full list; only scopes you hold can be
    added). Not your own account. Two steps: dry run shows before → after, then confirm."""
    if data.admin_user_id == ctx.user.admin_user_id:
        raise ToolError("forbidden", "Change your own access from the dashboard, not through the AI")
    changes = data.model_dump(exclude_unset=True, exclude={"admin_user_id", "dry_run", "confirm_token"})
    if not changes:
        raise ToolError("invalid_input", "Nothing to change")
    user = await _user(ctx, data.admin_user_id)
    if data.scopes is not None:
        added = set(data.scopes) - set(user.scopes)
        check_grantable(ctx, sorted(added))  # removing is always allowed; adding only what you hold
        changes["scopes"] = sorted(set(data.scopes))
    target = f"admin_user:{data.admin_user_id}:update"
    revision = fingerprint(user.status, *sorted(user.scopes), "|", *sorted(f"{k}={v}" for k, v in changes.items()))
    before = {"full_name": user.full_name, "status": user.status, "scopes": sorted(user.scopes)}
    if data.dry_run:
        return {"dry_run": True, "user": user.email, "before": before, "after": {**before, **changes},
                "confirm_token": ctx.confirm_token(target, revision)}
    ctx.check_confirm(data.confirm_token, target, revision)
    r = _r()
    out = await call(r.update_user(admin_user_id=data.admin_user_id, body=r.UpdateAdminRequest(**changes),
                                   admin=ctx.user, service=_service(ctx), audit=_audit(ctx)))
    ctx.record("identity.user.update", "admin_user", data.admin_user_id, before, changes)
    return dump(out)


class RevokeKeyIn(Input):
    api_key_id: UUID
    dry_run: bool = True
    confirm_token: str | None = None


@tool("team.api_key_revoke", title="Revoke an API key", scopes=ADMIN, risk=Risk.DESTRUCTIVE)
async def api_key_revoke(ctx: ToolContext, data: RevokeKeyIn) -> dict[str, Any]:
    """Revoke an API key: every caller using it stops working at once. Two steps: dry run, then confirm."""
    target = f"api_key:{data.api_key_id}:revoke"
    if data.dry_run:
        key = next((k for k in await _service(ctx).list_api_keys() if k.api_key_id == data.api_key_id), None)
        if key is None or key.revoked_at is not None:
            raise ToolError("not_found", "API key not found or already revoked")
        return {"dry_run": True, "key": {"name": key.name, "prefix": key.prefix, "scopes": sorted(key.scopes),
                                         "last_used_at": key.last_used_at},
                "confirm_token": ctx.confirm_token(target)}
    ctx.check_confirm(data.confirm_token, target)
    await call(_r().revoke_api_key(api_key_id=data.api_key_id, admin=ctx.user, service=_service(ctx),
                                   audit=_audit(ctx)))
    ctx.record("identity.api_key.revoke", "api_key", data.api_key_id, None, {"revoked": True})
    return {"revoked": True, "api_key_id": str(data.api_key_id)}
