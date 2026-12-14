"""The B2B AI toolkit contract: one registry of tools served at `/mcp` (and usable by in-app agents later).

Tools are thin adapters over the modules' application services, with the same scopes as the matching
REST routes. Writes are audited in `iam.audit_log` with `actor_kind = 'ai'` and the MCP client in
`after.via`. Publishing, destructive and financial tools (bulk sends count as financial) need a token
capability and always run dry run → confirm_token, even for full-access tokens.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from app.core.config import get_settings
from app.core.mcp.toolkit import (
    CAPABILITIES,
    CAPABILITY_DESTRUCTIVE,
    CAPABILITY_FINANCE,
    CAPABILITY_PUBLISH,
    Input,
    Risk,
    Tool,
    ToolError,
)
from app.core.mcp.toolkit import ToolContext as CoreToolContext
from app.core.mcp.toolkit import tool as core_tool
from app.modules.identity.domain.models import AdminUser
from app.modules.identity.domain.scopes import ALL, scope_grants

TOOLKIT: dict[str, Tool] = {}


@dataclass(frozen=True)
class AiAdmin:
    """The B2B admin as the shared MCP core expects it (`has_scope(*any_of)`)."""

    admin_user_id: UUID
    email: str
    full_name: str | None
    status: str
    scopes: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def of(cls, user: AdminUser) -> AiAdmin:
        return cls(user.admin_user_id, user.email, user.full_name, user.status, frozenset(user.scopes))

    def has_scope(self, *required: str) -> bool:
        return any(scope_grants(self.scopes, scope) for scope in required)

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    def as_user(self) -> AdminUser:
        return AdminUser(self.admin_user_id, self.email, self.full_name, self.status, self.scopes)


class ToolAudit:
    """`run_tool` writes audit rows through this: `iam.audit_log`, actor kind `ai`."""

    def __init__(self, session: Any) -> None:
        from app.modules.identity.infrastructure.repositories import SQLIdentityRepository

        self._repo = SQLIdentityRepository(session)

    async def record(self, *, actor_id: UUID, action: str, entity_type: str, entity_id: Any,
                     before: dict[str, Any] | None, after: dict[str, Any] | None) -> None:
        await self._repo.record_audit(actor_kind="ai", actor_id=actor_id, action=action, entity_type=entity_type,
                                      entity_id=str(entity_id) if entity_id is not None else None,
                                      before=before, after=after)


@dataclass
class ToolContext(CoreToolContext):
    """B2B context: `services` builds `AiServices` on first use."""

    def __post_init__(self) -> None:
        if self.services_factory is None:
            self.services_factory = _services_factory

    @property
    def user(self) -> AdminUser:
        """The calling admin as the modules' services expect it."""
        admin = self.admin
        return admin.as_user() if isinstance(admin, AiAdmin) else admin


def _services_factory(ctx: CoreToolContext) -> Any:
    from app.ai.services import AiServices

    return AiServices(ctx.session, get_settings())


def tool(name: str, *, title: str, scopes: tuple[str, ...], **kwargs: Any):
    """Register a B2B tool. `scopes` is mandatory: an empty tuple means "any AI token" (discovery only)."""
    if scopes is None:
        raise TypeError(f"{name}: tools must declare scopes (use () for any AI token)")
    return core_tool(name, title=title, registry=TOOLKIT, scopes=scopes, **kwargs)


def capability_enabled(capability: str) -> bool:
    return capability in get_settings().b2b_mcp_allowed_capabilities


def _token_grants(token_scopes: frozenset[str] | None, required: tuple[str, ...]) -> bool:
    if token_scopes is None or ALL in token_scopes:
        return True
    return any(scope_grants(token_scopes, scope) for scope in required)


def allowed(principal: Any, item: Tool) -> bool:
    """Server-side visibility: token scopes, capability, deployment allowlist and tool groups."""
    groups = getattr(principal, "groups", frozenset()) or frozenset()
    if item.group and groups and item.group not in groups:
        return False
    if item.capability:
        if item.capability not in (getattr(principal, "capabilities", frozenset()) or frozenset()):
            return False
        if not capability_enabled(item.capability):
            return False
    admin = getattr(principal, "admin", None)
    if admin is None:
        return False
    if not item.scopes:
        return True
    return admin.has_scope(*item.scopes) and _token_grants(principal.token_scopes, item.scopes)


def resource_allowed(principal: Any, scopes: tuple[str, ...], group: str | None) -> bool:
    groups = getattr(principal, "groups", frozenset()) or frozenset()
    if group and groups and group not in groups:
        return False
    if not scopes:
        return True
    return principal.admin.has_scope(*scopes) and _token_grants(principal.token_scopes, scopes)


def error_mapper(exc: Exception) -> ToolError:
    from app.core.mcp.toolkit import default_error_mapper

    return default_error_mapper(exc)


__all__ = [
    "AiAdmin",
    "CAPABILITIES",
    "CAPABILITY_DESTRUCTIVE",
    "CAPABILITY_FINANCE",
    "CAPABILITY_PUBLISH",
    "Input",
    "Risk",
    "TOOLKIT",
    "Tool",
    "ToolAudit",
    "ToolContext",
    "ToolError",
    "allowed",
    "capability_enabled",
    "error_mapper",
    "resource_allowed",
    "tool",
]
