"""Settings for AI access over MCP (`/mcp`), OAuth connectors and the AI toolkit. All on by default."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode

_LISTS = ("mcp_oauth_redirect_hosts", "b2b_mcp_allowed_hosts", "b2b_mcp_allowed_origins",
          "b2b_mcp_allowed_capabilities")


class AiSettings(BaseSettings):
    # B2B operations over MCP (`/mcp`): leads, pipeline, CRM, ActiveCampaign, automations, flows, emails.
    # Admins authenticate with an AI access token (`mb2b_at_...`) or an OAuth connector, and need `ai:use`.
    b2b_mcp_enabled: bool = True
    # OAuth 2.1 connectors (claude.ai, ChatGPT, Claude Desktop/Code, VS Code). The API root is the issuer
    # (/authorize, /token, /register, /revoke, /.well-known/*); consent happens in the dashboard.
    b2b_mcp_oauth_enabled: bool = True
    # Public URL of the B2B dashboard (consent page `{url}/oauth/consent`).
    dashboard_public_url: str = "http://localhost:5180"
    # Hosts OAuth clients may redirect to (exact host or `.suffix`; `scheme:` for app schemes); loopback
    # is always allowed.
    mcp_oauth_redirect_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["claude.ai", "claude.com", "chatgpt.com", "vscode.dev", "insiders.vscode.dev"],
        validation_alias="MCP_OAUTH_REDIRECT_HOSTS",
    )
    mcp_oauth_access_minutes: int = Field(default=60, gt=0, le=24 * 60)
    mcp_oauth_refresh_days: int = Field(default=30, gt=0, le=90)
    # Host headers accepted on /mcp (DNS-rebinding protection); empty = any host.
    b2b_mcp_allowed_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=list, validation_alias="B2B_MCP_ALLOWED_HOSTS"
    )
    # Origin headers accepted on /mcp (claude.ai's cloud connector sends `Origin: https://claude.ai`).
    b2b_mcp_allowed_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["https://claude.ai", "https://claude.com", "https://chatgpt.com"],
        validation_alias="B2B_MCP_ALLOWED_ORIGINS",
    )
    b2b_mcp_max_body_kb: int = Field(default=512, gt=0)
    # Tool calls per token per minute (per API process).
    b2b_mcp_rate_limit_per_minute: int = Field(default=120, gt=0)
    # Capabilities a token may use at all (publish, destructive, finance). A token still needs the capability
    # ticked by its admin, and every such tool still runs dry run → confirm.
    b2b_mcp_allowed_capabilities: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["publish", "destructive", "finance"],
        validation_alias="B2B_MCP_ALLOWED_CAPABILITIES",
    )
    # Signs two-step confirm tokens and confidential OAuth client secrets. Derived from
    # IDENTITY_JWT_SECRET when left at the default.
    b2b_mcp_confirm_secret: str = "development-b2b-mcp-confirm-secret"

    @field_validator(*_LISTS, mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value
