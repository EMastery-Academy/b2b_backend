"""MCP endpoints protected by the shared OAuth authorization server.

One issuer (the API root) serves every MCP endpoint of the API. Each endpoint is an `McpResource`:
its path, the token prefixes its access and refresh tokens carry, and what a connection may be
granted (scopes, capabilities, tool groups, full access). The composition root builds the list
(`app.modules.admin.ai.oauth_setup.oauth_policy`); this package never imports a module.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class McpResource:
    key: str  # "labs", "admin"
    path: str  # "/mcp", "/mcp/admin"
    name: str  # shown on the consent page and in the protected-resource metadata
    access_prefix: str
    refresh_prefix: str
    offered_scopes: tuple[str, ...]
    default_scopes: tuple[str, ...]
    gate_scope: str = ""
    capabilities: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    # Scope an admin needs to consent to "full access" (every scope they hold); "" = never offered.
    full_access_scope: str = ""
    # Scope an admin needs to keep the connection alive with no end date; "" = never offered.
    no_expiry_scope: str = ""

    @property
    def supports_full_access(self) -> bool:
        return bool(self.full_access_scope)


FULL_ACCESS_SCOPE = "*"

__all__ = ["FULL_ACCESS_SCOPE", "McpResource"]
