"""The MCP endpoint the API's OAuth server protects (`/mcp`) and the policy built from it.

The API root is the issuer (`/authorize`, `/token`, `/register`, `/revoke`, `/.well-known/*`); consent
happens in the dashboard at `{DASHBOARD_PUBLIC_URL}/oauth/consent`. Access tokens are `mb2b_at_`, refresh
tokens `mb2b_rt_`. Admins holding `ai:full_access` may connect with every scope they hold, and those
holding `ai:no_expiry` may connect without an end date.
"""

from __future__ import annotations

from app.core.config import Settings
from app.core.mcp.oauth.policy import OAuthPolicy
from app.core.mcp.oauth.resources import McpResource
from app.core.mcp.toolkit import CAPABILITIES
from app.modules.identity.domain.scopes import AI_FULL_ACCESS, AI_NO_EXPIRY, AI_USE


def b2b_resource() -> McpResource:
    from app.ai.config import offered_scopes, tool_groups
    from app.ai.tokens import PREFIX, REFRESH_PREFIX

    scopes = offered_scopes()
    return McpResource(
        key="b2b", path="/mcp", name="Mastery B2B operations", access_prefix=PREFIX, refresh_prefix=REFRESH_PREFIX,
        offered_scopes=scopes, default_scopes=scopes, gate_scope=AI_USE, capabilities=CAPABILITIES,
        groups=tool_groups(), full_access_scope=AI_FULL_ACCESS, no_expiry_scope=AI_NO_EXPIRY,
    )


def oauth_enabled(settings: Settings) -> bool:
    return settings.b2b_mcp_enabled and settings.b2b_mcp_oauth_enabled


def oauth_policy(settings: Settings) -> OAuthPolicy:
    from app.ai.config import confirm_secret

    return OAuthPolicy.build(settings, (b2b_resource(),), secret_seed=confirm_secret(settings))


def resource_metadata_url(settings: Settings) -> str | None:
    if not oauth_enabled(settings):
        return None
    return f"{settings.api_public_base_url.rstrip('/')}/.well-known/oauth-protected-resource/mcp"


__all__ = ["b2b_resource", "oauth_enabled", "oauth_policy", "resource_metadata_url"]
