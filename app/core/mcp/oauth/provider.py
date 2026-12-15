"""`McpOAuthProvider`: the MCP SDK's `OAuthAuthorizationServerProvider`, backed by SQL Server.

It serves every MCP endpoint registered in the policy (`/mcp` B2B operations): the
`resource` of the authorize request picks the endpoint, and its access/refresh tokens carry that
endpoint's prefixes, so each server's verifier only accepts its own tokens.

The SDK's handlers (`mcp.server.auth.routes.create_auth_routes`) do the protocol work: request
parsing, PKCE S256, redirect-URI matching, client authentication, error responses. This class only
stores and loads things:

- `register_client` (DCR) refuses redirect URIs outside the policy and replaces the SDK's random
  secret with HMAC(key, client_id), so no client secret is ever stored.
- `get_client` also accepts Client ID Metadata Document URLs (`cimd.py`).
- `authorize` stores the request and sends the browser to the admin app's consent page. The
  admin approves there (`app.ai.oauth.consent.OAuthConsentService`), which creates the grant and the code.
- Codes are single use. Refresh tokens rotate, and presenting a rotated one again revokes the
  whole grant (RFC 9700 §4.14.2).
- Access tokens are `iam.ai_tokens` rows with `kind = 'oauth'`, so the MCP servers verify them
  exactly like PATs (`AiTokenService.verify`), plus a check that the grant is live. A grant's
  capabilities, tool groups and full access are copied onto each access token.
- A grant marked `never_expires` gets refresh tokens without an end date (they still rotate).
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from app.core.mcp.oauth.cimd import CACHE_HOURS, fetch_document, is_metadata_url
from app.core.mcp.oauth.policy import REQUEST_MINUTES, OAuthPolicy
from app.core.mcp.oauth.resources import FULL_ACCESS_SCOPE, McpResource
from app.core.mcp.oauth.store import GrantRow, OAuthStore, utcnow

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Any]  # async context manager yielding an AsyncSession


def epoch(value: datetime) -> int:
    return int(value.replace(tzinfo=UTC).timestamp())


def client_info(policy: OAuthPolicy, metadata: dict[str, Any]) -> OAuthClientInformationFull:
    info = OAuthClientInformationFull.model_validate(metadata)
    if info.token_endpoint_auth_method not in (None, "none"):
        info.client_secret = policy.client_secret(info.client_id)
        info.client_secret_expires_at = 0
    if not info.scope:
        # A client that declares no scope (ChatGPT's metadata document) may ask for any offered scope: ChatGPT
        # requests every `scopes_supported` of the endpoint it connects to, and the consent screen narrows them.
        info.scope = " ".join(policy.all_offered_scopes)
    return info


class McpOAuthProvider:
    def __init__(self, policy: OAuthPolicy, session_factory: SessionFactory, *,
                 fetch: Callable[..., Any] = fetch_document) -> None:
        self.policy = policy
        self._sessions = session_factory
        self._fetch = fetch

    # ------------------------------------------------------------------ clients

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if not client_id or len(client_id) > 400:
            return None
        async with self._sessions() as session:
            store = OAuthStore(session)
            row = await store.get_client(client_id)
            fresh = row is not None and (row.source != "cimd" or utcnow() - (row.last_seen_at or row.created_at)
                                         < timedelta(hours=CACHE_HOURS))
            if fresh and row is not None:
                return client_info(self.policy, row.metadata)
            if not is_metadata_url(client_id):
                return None
            try:
                metadata = await self._fetch(self.policy, client_id)
            except Exception as exc:  # noqa: BLE001 - refused document or network error = unknown client
                logger.info("Client metadata document %s refused: %s", client_id, exc)
                return client_info(self.policy, row.metadata) if row is not None else None
            await store.save_client(client_id, metadata.get("client_name"), "cimd", metadata)
            await store.commit()
            return client_info(self.policy, metadata)

    async def register_client(self, client_info_: OAuthClientInformationFull) -> None:
        uris = [str(uri) for uri in client_info_.redirect_uris or []]
        if not uris:
            raise RegistrationError("invalid_redirect_uri", "redirect_uris is required")
        refused = [uri for uri in uris if self.policy.redirect_kind(uri) is None]
        if refused:
            raise RegistrationError(
                "invalid_redirect_uri",
                f"Redirect URI not allowed: {refused[0]}. Allowed: https on "
                f"{', '.join(self.policy.redirect_hosts) or 'no hosts'}, or http loopback.",
            )
        unknown = set((client_info_.scope or "").split()) - set(self.policy.all_offered_scopes)
        if unknown:
            raise RegistrationError("invalid_client_metadata", f"Unknown scopes: {', '.join(sorted(unknown))}")
        # Replace the SDK's random secret with a derived one, so nothing secret is stored.
        if client_info_.client_secret is not None:
            client_info_.client_secret = self.policy.client_secret(client_info_.client_id)
        if not client_info_.client_name:
            client_info_.client_name = self.policy.redirect_host(uris[0])
        metadata = client_info_.model_dump(mode="json", exclude={"client_secret", "client_secret_expires_at"},
                                           exclude_none=True)
        async with self._sessions() as session:
            store = OAuthStore(session)
            await store.save_client(client_info_.client_id, client_info_.client_name, "dcr", metadata)
            await store.commit()

    # ------------------------------------------------------------------ authorize → consent

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        target = self.policy.resource_for(params.resource)
        if target is None:
            urls = ", ".join(self.policy.resource_url(item) for item in self.policy.resources)
            raise AuthorizeError("invalid_request", f"Unknown resource; use one of {urls}")
        if self.policy.redirect_kind(str(params.redirect_uri)) is None:
            raise AuthorizeError("invalid_request", "Redirect URI not allowed")
        # Clients often send the scopes they registered with (possibly another endpoint's): keep the ones
        # this endpoint offers and fall back to its defaults; the admin picks the final set on consent.
        requested = [scope for scope in (params.scopes or ()) if scope in target.offered_scopes]
        requested = requested or list(target.default_scopes)
        if not requested:
            raise AuthorizeError("invalid_scope", f"Request one of: {' '.join(target.offered_scopes)}")
        stored = {
            "state": params.state,
            "scopes": sorted(set(requested)),
            "code_challenge": params.code_challenge,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": self.policy.resource_url(target),
            "resource_key": target.key,
        }
        async with self._sessions() as session:
            store = OAuthStore(session)
            request_id = await store.create_request(client.client_id, stored,
                                                    utcnow() + timedelta(minutes=REQUEST_MINUTES))
            await store.commit()
        return f"{self.policy.consent_url}?request={request_id}"

    # ------------------------------------------------------------------ codes

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        async with self._sessions() as session:
            row = await OAuthStore(session).get_code(authorization_code)
        if row is None or row.used_at is not None or row.client_id != client.client_id:
            return None
        p = row.params
        return AuthorizationCode(
            code=authorization_code, scopes=p["scopes"], expires_at=float(epoch(row.expires_at)),
            client_id=row.client_id, code_challenge=p["code_challenge"], redirect_uri=p["redirect_uri"],
            redirect_uri_provided_explicitly=p["redirect_uri_provided_explicitly"], resource=p.get("resource"),
            subject=str(row.grant_id),
        )

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        async with self._sessions() as session:
            store = OAuthStore(session)
            if not await store.use_code(authorization_code.code):
                raise TokenError("invalid_grant", "authorization code was already used")
            grant = await store.get_grant(_grant_id(authorization_code.subject))
            if grant is None or grant.revoked_at is not None:
                await store.commit()
                raise TokenError("invalid_grant", "the connection was revoked")
            token = await self._issue(store, grant, client, authorization_code.scopes,
                                      authorization_code.resource)
            await store.commit()
            return token

    # ------------------------------------------------------------------ refresh

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        if self.policy.resource_for_refresh(refresh_token) is None:
            return None
        async with self._sessions() as session:
            store = OAuthStore(session)
            row = await store.get_refresh_token(refresh_token)
            if row is None or row.client_id != client.client_id:
                return None
            if row.rotated_at is not None:
                # A rotated token came back: it was stolen or replayed. Disconnect the app.
                await store.revoke_grant(row.grant_id, "refresh_reuse")
                await store.commit()
                logger.warning("Refresh token reuse for grant %s; grant revoked", row.grant_id)
                return None
            grant = await store.get_grant(row.grant_id)
        if grant is None or grant.revoked_at is not None:
            return None
        return RefreshToken(token=refresh_token, client_id=row.client_id, scopes=row.scopes,
                            expires_at=epoch(row.expires_at) if row.expires_at else None, resource=row.resource,
                            subject=str(row.grant_id))

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        async with self._sessions() as session:
            store = OAuthStore(session)
            grant_id = _grant_id(refresh_token.subject)
            if not await store.rotate_refresh_token(refresh_token.token):
                await store.revoke_grant(grant_id, "refresh_reuse")
                await store.commit()
                raise TokenError("invalid_grant", "refresh token was already used")
            grant = await store.get_grant(grant_id)
            if grant is None or grant.revoked_at is not None:
                await store.commit()
                raise TokenError("invalid_grant", "the connection was revoked")
            narrowed = [scope for scope in scopes if scope in grant.scopes] or list(grant.scopes)
            token = await self._issue(store, grant, client, narrowed, refresh_token.resource)
            await store.commit()
            return token

    # ------------------------------------------------------------------ access tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        target = self.policy.resource_for_access(token)
        if target is None:
            return None
        async with self._sessions() as session:
            row = await OAuthStore(session).get_access_token(token)
        if row is None or row["revoked_at"] is not None or row["expires_at"] <= utcnow():
            return None
        return AccessToken(token=token, client_id="", scopes=row["scopes"], expires_at=epoch(row["expires_at"]),
                           resource=self.policy.resource_url(target), subject=str(row["grant_id"]))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """RFC 7009: revoking either token disconnects the app (grant, access and refresh tokens)."""
        if not token.subject:
            return
        async with self._sessions() as session:
            store = OAuthStore(session)
            await store.revoke_grant(_grant_id(token.subject), "client_revoked")
            await store.commit()

    # ------------------------------------------------------------------ helpers

    def grant_resource(self, grant: GrantRow) -> McpResource:
        """The endpoint a grant is for (rows from before multi-resource OAuth are the default one)."""
        if grant.resource:
            for item in self.policy.resources:
                if item.path == grant.resource:
                    return item
            raise TokenError("invalid_grant", "this connection's MCP endpoint is no longer served")
        return self.policy.default_resource

    async def _issue(self, store: OAuthStore, grant: GrantRow, client: OAuthClientInformationFull,
                     scopes: list[str], resource: str | None) -> OAuthToken:
        target = self.grant_resource(grant)
        now = utcnow()
        access = target.access_prefix + secrets.token_urlsafe(30)
        refresh = target.refresh_prefix + secrets.token_urlsafe(40)
        name = client.client_name or client.client_id
        if grant.full_access:
            scopes = [FULL_ACCESS_SCOPE]
        await store.create_access_token(
            secret=access, admin_user_id=grant.admin_user_id, grant_id=grant.grant_id, name=name, scopes=scopes,
            expires_at=now + timedelta(minutes=self.policy.access_minutes),
            capabilities=[cap for cap in grant.capabilities if cap in target.capabilities],
            groups=[group for group in grant.groups if group in target.groups], full_access=grant.full_access)
        await store.create_refresh_token(
            secret=refresh, grant_id=grant.grant_id, client_id=client.client_id, scopes=scopes,
            resource=resource or self.policy.resource_url(target),
            expires_at=None if grant.never_expires else now + timedelta(days=self.policy.refresh_days))
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=self.policy.access_minutes * 60,
                          scope=" ".join(sorted(scopes)), refresh_token=refresh)


def _grant_id(subject: str | None) -> UUID:
    if not subject:
        raise TokenError("invalid_grant", "token has no connection")
    return UUID(subject)

