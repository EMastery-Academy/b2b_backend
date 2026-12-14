"""Starlette routes of the MCP authorization server, mounted at the API root by `create_app`.

| Path | What |
| --- | --- |
| `/.well-known/oauth-protected-resource<endpoint>` per MCP endpoint (e.g. `/mcp`, `/mcp/admin`; the bare path = the default endpoint) | RFC 9728: the endpoint is protected by this issuer |
| `/.well-known/oauth-authorization-server` (and `/.well-known/openid-configuration`) | RFC 8414 metadata |
| `/register` | RFC 7591 dynamic client registration |
| `/authorize` | parks the request, redirects to the admin app's consent page |
| `/token` | code (+ PKCE) and refresh-token grants |
| `/revoke` | RFC 7009: disconnects the app |

The handlers are the MCP SDK's (`create_auth_routes`); `McpOAuthProvider` stores state. Our own
metadata replaces the SDK's to also advertise public clients (`none`) and client ID metadata documents.
`/register` and `/authorize` are rate limited per client IP.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict, deque

from mcp.server.auth.handlers.metadata import MetadataHandler, ProtectedResourceMetadataHandler
from mcp.server.auth.routes import build_metadata, cors_middleware, create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import ProtectedResourceMetadata
from pydantic import AnyHttpUrl
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.database import async_session_factory
from app.core.mcp.oauth.policy import OAuthPolicy
from app.core.mcp.oauth.provider import McpOAuthProvider
from app.core.mcp.oauth.resources import McpResource

AS_METADATA_PATH = "/.well-known/oauth-authorization-server"
OIDC_ALIAS_PATH = "/.well-known/openid-configuration"
RS_METADATA_ROOT = "/.well-known/oauth-protected-resource"
LIMITED_PATHS = {"/register": 20, "/authorize": 60}  # requests per IP per minute


def resource_metadata_url(policy: OAuthPolicy, resource: McpResource | None = None) -> str:
    return f"{policy.issuer}{RS_METADATA_ROOT}{(resource or policy.default_resource).path}"


class PerIpLimit:
    """Sliding one-minute window per client IP (per API process), answering 429 when exceeded."""

    def __init__(self, app: ASGIApp, per_minute: int) -> None:
        self.app = app
        self.per_minute = per_minute
        self._calls: dict[str, deque[float]] = defaultdict(deque)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("method") != "OPTIONS":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            forwarded = headers.get("x-forwarded-for", "").split(",")[0].strip()
            ip = forwarded or (scope.get("client") or ("?", 0))[0]
            now = time.monotonic()
            calls = self._calls[ip]
            while calls and now - calls[0] >= 60:
                calls.popleft()
            if len(calls) >= self.per_minute:
                body = json.dumps({"error": "slow_down", "error_description": "Too many requests"}).encode()
                await send({"type": "http.response.start", "status": 429, "headers": [
                    (b"content-type", b"application/json"), (b"retry-after", b"60"),
                    (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
            calls.append(now)
        await self.app(scope, receive, send)


def oauth_routes(policy: OAuthPolicy, *, provider: McpOAuthProvider | None = None) -> list[Route]:
    provider = provider or McpOAuthProvider(policy, async_session_factory)
    issuer = AnyHttpUrl(policy.issuer)
    registration = ClientRegistrationOptions(enabled=True, valid_scopes=list(policy.all_offered_scopes),
                                             default_scopes=list(policy.default_resource.default_scopes))
    revocation = RevocationOptions(enabled=True)

    # Strings, not AnyHttpUrl: the metadata models keep a path-less issuer without a trailing slash, and
    # RFC 8414/9207 compare `issuer` (and the `iss` we return on redirects) as exact strings.
    metadata = build_metadata(policy.issuer, None, registration, revocation)  # type: ignore[arg-type]
    metadata.token_endpoint_auth_methods_supported = ["none", "client_secret_post", "client_secret_basic"]
    metadata.client_id_metadata_document_supported = True
    as_handler = cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"])

    routes: list[Route] = []
    for resource in policy.resources:
        rs_metadata = ProtectedResourceMetadata(
            resource=policy.resource_url(resource), authorization_servers=[policy.issuer],  # type: ignore[list-item]
            scopes_supported=list(resource.offered_scopes), resource_name=resource.name,
        )
        rs_handler = cors_middleware(ProtectedResourceMetadataHandler(rs_metadata).handle, ["GET", "OPTIONS"])
        routes.append(Route(f"{RS_METADATA_ROOT}{resource.path}", endpoint=rs_handler, methods=["GET", "OPTIONS"]))
        if resource is policy.default_resource:
            routes.append(Route(RS_METADATA_ROOT, endpoint=rs_handler, methods=["GET", "OPTIONS"]))
    routes += [
        Route(AS_METADATA_PATH, endpoint=as_handler, methods=["GET", "OPTIONS"]),
        Route(OIDC_ALIAS_PATH, endpoint=as_handler, methods=["GET", "OPTIONS"]),
    ]
    for route in create_auth_routes(provider, issuer, client_registration_options=registration,
                                     revocation_options=revocation):
        if route.path == AS_METADATA_PATH:
            continue  # ours above
        limit = LIMITED_PATHS.get(route.path)
        app = PerIpLimit(route.app, limit) if limit else route.app
        routes.append(Route(route.path, endpoint=app, methods=sorted(route.methods or [])))
    return routes
