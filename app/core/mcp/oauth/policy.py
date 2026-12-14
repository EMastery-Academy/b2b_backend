"""MCP OAuth policy: URLs, protected resources, which redirect URIs a client may use, client secrets,
lifetimes.

Redirect URIs must be one of:
- `https://` on a host in `LABS_MCP_OAUTH_REDIRECT_HOSTS` (exact host, or `.example.com` for any
  subdomain): the connector platforms (claude.ai, chatgpt.com, vscode.dev, …);
- loopback `http://127.0.0.1|localhost|[::1]:<any port>`: desktop and CLI clients (Claude Code,
  Claude Desktop, MCP Inspector, Gemini CLI) per RFC 8252 §7.3;
- a private-use scheme listed in the same setting with a trailing colon (e.g. `cursor:`).

Client secrets are never stored: a confidential client's secret is HMAC(key, client_id), recomputed
whenever the SDK needs it.

Resources (RFC 8707): every MCP endpoint of the API is one `McpResource`. A request without a
`resource` (or naming the issuer) is for the first resource, which keeps older clients of `/mcp`
working.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.core.config import Settings
from app.core.mcp.oauth.resources import McpResource

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
REQUEST_MINUTES = 10
CODE_MINUTES = 5


@dataclass(frozen=True, slots=True)
class OAuthPolicy:
    issuer: str
    consent_url: str
    redirect_hosts: tuple[str, ...]
    schemes: tuple[str, ...]
    access_minutes: int
    refresh_days: int
    secret_key: bytes
    resources: tuple[McpResource, ...]

    @classmethod
    def build(cls, settings: Settings, resources: tuple[McpResource, ...], *, secret_seed: str) -> OAuthPolicy:
        if not resources:
            raise ValueError("OAuthPolicy needs at least one MCP resource")
        issuer = settings.api_public_base_url.rstrip("/")
        entries = [entry.strip().lower() for entry in settings.mcp_oauth_redirect_hosts if entry.strip()]
        return cls(
            issuer=issuer,
            consent_url=f"{settings.dashboard_public_url.rstrip('/')}/oauth/consent",
            redirect_hosts=tuple(entry for entry in entries if not entry.endswith(":")),
            schemes=tuple(entry[:-1] for entry in entries if entry.endswith(":")),
            access_minutes=settings.mcp_oauth_access_minutes,
            refresh_days=settings.mcp_oauth_refresh_days,
            # HMAC key for confidential clients: their secret is an HMAC of the client_id.
            secret_key=hashlib.sha256(b"b2b-mcp-oauth-client:" + secret_seed.encode()).digest(),
            resources=tuple(resources),
        )

    # ------------------------------------------------------------------ resources

    @property
    def default_resource(self) -> McpResource:
        return self.resources[0]

    @property
    def mcp_url(self) -> str:
        """URL of the default resource (kept for callers written for the single `/mcp` endpoint)."""
        return self.resource_url(self.default_resource)

    def resource_url(self, resource: McpResource) -> str:
        return f"{self.issuer}{resource.path}"

    def resource_for(self, resource: str | None) -> McpResource | None:
        """RFC 8707 resource indicator → the protected endpoint (absent or the issuer = the default)."""
        if not resource:
            return self.default_resource
        wanted = resource.rstrip("/")
        if wanted == self.issuer:
            return self.default_resource
        for item in self.resources:
            if wanted == self.resource_url(item):
                return item
        return None

    def resource_by_key(self, key: str | None) -> McpResource | None:
        for item in self.resources:
            if item.key == key or (key is None and item is self.default_resource):
                return item
        return None

    def resource_for_access(self, token: str) -> McpResource | None:
        return next((item for item in self.resources if token.startswith(item.access_prefix)), None)

    def resource_for_refresh(self, token: str) -> McpResource | None:
        return next((item for item in self.resources if token.startswith(item.refresh_prefix)), None)

    def resource_ok(self, resource: str | None) -> bool:
        return self.resource_for(resource) is not None

    @property
    def all_offered_scopes(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for item in self.resources:
            for scope in item.offered_scopes:
                seen.setdefault(scope, None)
        return tuple(seen)

    # ------------------------------------------------------------------ redirect URIs

    def _host_listed(self, host: str) -> bool:
        host = host.lower()
        for entry in self.redirect_hosts:
            if entry.startswith("."):
                if host.endswith(entry) or host == entry[1:]:
                    return True
            elif host == entry:
                return True
        return False

    def redirect_kind(self, uri: str) -> str | None:
        """'web' (listed https host), 'loopback', 'app' (listed private scheme), or None (refused)."""
        try:
            parts = urlsplit(uri)
        except ValueError:
            return None
        if parts.fragment:
            return None
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        if scheme == "https" and host and self._host_listed(host):
            return "web"
        if scheme in ("http", "https") and host in LOOPBACK_HOSTS:
            return "loopback"
        if scheme and scheme in self.schemes:
            return "app"
        return None

    def redirect_host(self, uri: str) -> str:
        parts = urlsplit(uri)
        return parts.hostname or f"{parts.scheme}:"

    # ------------------------------------------------------------------ client secrets

    def client_secret(self, client_id: str) -> str:
        return hmac.new(self.secret_key, client_id.encode("utf-8"), hashlib.sha256).hexdigest()
