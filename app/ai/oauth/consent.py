"""Consent and connected apps: what the admin dashboard does with the MCP OAuth flow.

`authorize` (provider) parks the client's request and sends the browser to the B2B dashboard's
`/oauth/consent?request=<id>`. The signed-in admin sees who is asking, for which MCP endpoint
(`/mcp`, B2B operations) and for what, then:

- `approve`: narrows the scopes to what they choose (never beyond their own), picks capabilities and
  tool groups, and optionally **full access** (every scope they hold, every
  capability; needs `ai:full_access`) and **never expires** (refresh tokens without an end
  date; needs `ai:no_expiry`). It creates or refreshes the grant, mints a single-use code and
  returns the client's redirect URL.
- `deny`: returns the client's redirect URL with `error=access_denied`.

`list_grants` / `revoke_grant` back the "Connected apps" cards.

Full access is still bounded by the admin's *current* scopes on every request (the token verifier
intersects them), and risky tools still need the dry-run → confirm round trip.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from mcp.server.auth.provider import construct_redirect_uri
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.errors import DomainError, NotFoundError, ValidationError
from app.core.mcp.oauth.policy import CODE_MINUTES, OAuthPolicy
from app.core.mcp.oauth.resources import FULL_ACCESS_SCOPE, McpResource
from app.core.mcp.oauth.store import MAX_GRANTS_PER_ADMIN, GrantRow, OAuthStore, utcnow
from app.modules.identity.domain.models import AdminUser
from app.modules.identity.domain.scopes import scope_grants


class ConsentForbiddenError(DomainError):
    """The admin may not grant what was asked (full access / never expires without the scope)."""


@dataclass(slots=True)
class ConsentView:
    request_id: UUID
    client_id: str
    client_name: str
    client_uri: str | None
    source: str
    redirect_host: str
    redirect_kind: str
    verified: bool
    requested_scopes: list[str]
    offered_scopes: list[str]
    already_connected: bool
    expires_at: datetime
    resource_key: str
    resource_name: str
    resource_url: str
    offered_capabilities: list[str]
    offered_groups: list[str]
    can_full_access: bool
    can_never_expire: bool


@dataclass(slots=True)
class Decision:
    redirect_to: str
    grant_id: UUID | None
    client_id: str
    client_name: str
    scopes: list[str]
    resource_key: str = ""
    full_access: bool = False
    never_expires: bool = False


class OAuthConsentService:
    def __init__(self, session: AsyncSession, policy: OAuthPolicy) -> None:
        self.store = OAuthStore(session)
        self.policy = policy

    # ------------------------------------------------------------------ helpers

    async def _pending(self, request_id: UUID):  # noqa: ANN202 - (request, client)
        request = await self.store.get_request(request_id)
        if request is None or request.decided_at is not None or request.expires_at <= utcnow():
            raise NotFoundError("This connection request has expired or was already answered. "
                                "Start the connection again from the AI app.")
        client = await self.store.get_client(request.client_id)
        if client is None:
            raise NotFoundError("The app that asked for access is no longer registered")
        return request, client

    def _resource(self, params: dict, admin: AdminUser) -> McpResource:
        target = self.policy.resource_by_key(params.get("resource_key")) or self.policy.resource_for(
            params.get("resource"))
        if target is None:
            raise NotFoundError("The MCP endpoint this request was for is no longer served")
        if target.gate_scope and not scope_grants(admin.scopes, target.gate_scope):
            raise ConsentForbiddenError(f"Connecting AI apps to {target.name} needs the {target.gate_scope} permission")
        return target

    @staticmethod
    def offered(admin: AdminUser, resource: McpResource) -> list[str]:
        return [scope for scope in resource.offered_scopes if scope_grants(admin.scopes, scope)]

    @staticmethod
    def can_full_access(admin: AdminUser, resource: McpResource) -> bool:
        return resource.supports_full_access and scope_grants(admin.scopes, resource.full_access_scope)

    @staticmethod
    def can_never_expire(admin: AdminUser, resource: McpResource) -> bool:
        return bool(resource.no_expiry_scope) and scope_grants(admin.scopes, resource.no_expiry_scope)

    # ------------------------------------------------------------------ consent

    async def get_request(self, request_id: UUID, admin: AdminUser) -> ConsentView:
        request, client = await self._pending(request_id)
        target = self._resource(request.params, admin)
        redirect_uri = request.params["redirect_uri"]
        kind = self.policy.redirect_kind(redirect_uri) or "unknown"
        offered = self.offered(admin, target)
        return ConsentView(
            request_id=request.request_id,
            client_id=client.client_id,
            client_name=client.client_name or self.policy.redirect_host(redirect_uri),
            client_uri=client.metadata.get("client_uri"),
            source=client.source,
            redirect_host=self.policy.redirect_host(redirect_uri),
            redirect_kind=kind,
            # Listed connector platforms are "verified"; loopback means an app on this computer.
            verified=kind == "web",
            requested_scopes=[scope for scope in request.params["scopes"] if scope in offered],
            offered_scopes=offered,
            already_connected=await self.store.active_grant(
                admin.admin_user_id, client.client_id, target.path,
                default_resource=self.policy.default_resource.path) is not None,
            expires_at=request.expires_at,
            resource_key=target.key,
            resource_name=target.name,
            resource_url=self.policy.resource_url(target),
            offered_capabilities=list(target.capabilities),
            offered_groups=list(target.groups),
            can_full_access=self.can_full_access(admin, target),
            can_never_expire=self.can_never_expire(admin, target),
        )

    async def approve(
        self,
        request_id: UUID,
        admin: AdminUser,
        scopes: list[str],
        *,
        capabilities: list[str] | None = None,
        groups: list[str] | None = None,
        full_access: bool = False,
        never_expires: bool = False,
    ) -> Decision:
        request, client = await self._pending(request_id)
        target = self._resource(request.params, admin)
        if full_access and not self.can_full_access(admin, target):
            raise ConsentForbiddenError(
                f"Full access needs the {target.full_access_scope or 'full access'} permission"
                if target.supports_full_access else "This MCP endpoint does not offer full access")
        if never_expires and not self.can_never_expire(admin, target):
            raise ConsentForbiddenError(
                f"A connection without an end date needs the {target.no_expiry_scope or 'no expiry'} permission"
                if target.no_expiry_scope else "This MCP endpoint does not offer connections without an end date")
        if full_access:
            chosen = [FULL_ACCESS_SCOPE]
            chosen_caps = list(target.capabilities)
            chosen_groups: list[str] = []
        else:
            offered = self.offered(admin, target)
            chosen = sorted({scope for scope in scopes if scope in offered})
            refused = sorted(set(scopes) - set(offered))
            if refused:
                raise ValidationError(f"You cannot grant {', '.join(refused)} for {target.name}")
            if not chosen:
                raise ValidationError("Pick at least one scope")
            chosen_caps = sorted(set(capabilities or ()))
            bad_caps = [cap for cap in chosen_caps if cap not in target.capabilities]
            if bad_caps:
                raise ValidationError(f"Unknown capabilities: {', '.join(bad_caps)}")
            chosen_groups = sorted(set(groups or ()))
            bad_groups = [group for group in chosen_groups if group not in target.groups]
            if bad_groups:
                raise ValidationError(f"Unknown tool groups: {', '.join(bad_groups)}")
        default_path = self.policy.default_resource.path
        existing = await self.store.active_grant(admin.admin_user_id, client.client_id, target.path,
                                                 default_resource=default_path)
        if existing is None and await self.store.count_active_grants(admin.admin_user_id) >= MAX_GRANTS_PER_ADMIN:
            raise ValidationError(f"At most {MAX_GRANTS_PER_ADMIN} connected apps; disconnect one first")
        if not await self.store.decide_request(request_id):
            raise NotFoundError("This connection request has expired or was already answered")
        grant_id = await self.store.save_grant(
            admin.admin_user_id, client.client_id, chosen, resource=target.path, default_resource=default_path,
            capabilities=chosen_caps, groups=chosen_groups, full_access=full_access, never_expires=never_expires)
        code = secrets.token_urlsafe(32)
        params = dict(request.params)
        params["scopes"] = chosen
        await self.store.create_code(code, grant_id, client.client_id, params,
                                     utcnow() + timedelta(minutes=CODE_MINUTES))
        await self.store.commit()
        return Decision(
            redirect_to=construct_redirect_uri(params["redirect_uri"], code=code, state=params.get("state"),
                                               iss=self.policy.issuer),
            grant_id=grant_id, client_id=client.client_id, client_name=client.client_name or client.client_id,
            scopes=chosen, resource_key=target.key, full_access=full_access, never_expires=never_expires,
        )

    async def deny(self, request_id: UUID, admin: AdminUser) -> Decision:
        request, client = await self._pending(request_id)
        await self.store.decide_request(request_id)
        await self.store.commit()
        return Decision(
            redirect_to=construct_redirect_uri(
                request.params["redirect_uri"], error="access_denied",
                error_description="The administrator declined the connection", state=request.params.get("state"),
                iss=self.policy.issuer),
            grant_id=None, client_id=client.client_id, client_name=client.client_name or client.client_id, scopes=[],
        )

    # ------------------------------------------------------------------ connected apps

    def grant_resource_key(self, grant: GrantRow) -> str:
        if not grant.resource:
            return self.policy.default_resource.key
        for item in self.policy.resources:
            if item.path == grant.resource:
                return item.key
        return grant.resource

    async def list_grants(self, admin: AdminUser, *, resource_key: str | None = None) -> list[GrantRow]:
        grants = await self.store.list_grants(admin.admin_user_id)
        if resource_key is None:
            return grants
        return [grant for grant in grants if self.grant_resource_key(grant) == resource_key]

    async def revoke_grant(self, admin: AdminUser, grant_id: UUID) -> GrantRow:
        grant = await self.store.get_grant(grant_id)
        if grant is None or grant.admin_user_id != admin.admin_user_id:
            raise NotFoundError("Connected app not found")
        await self.store.revoke_grant(grant_id, "admin_revoked")
        await self.store.commit()
        refreshed = await self.store.get_grant(grant_id)
        assert refreshed is not None
        return refreshed


__all__ = ["ConsentForbiddenError", "ConsentView", "Decision", "OAuthConsentService"]
