"""Shared MCP hosting layer: tool contract, registries, transport and bearer auth.

Ported from the B2C backend (same contract). One MCP server uses it: `mastery-b2b` at `/mcp`
(`app/ai/mcp`), the B2B admin operations toolkit.

Nothing here imports a business module: the servers supply their own toolkit, principal,
permission check, service runner, resources and prompts.
"""

from app.core.mcp.auth import AuthFailure, BearerAuth
from app.core.mcp.prompts import Prompt, PromptArgument, PromptRegistry
from app.core.mcp.resources import (
    Resource,
    ResourceForbidden,
    ResourceNotFound,
    ResourceRegistry,
    ResourceTemplate,
)
from app.core.mcp.server import ToolkitMcp, mcp_name
from app.core.mcp.toolkit import (
    CAPABILITIES,
    CONFIRM_TTL_SECONDS,
    AuditEntry,
    Input,
    Risk,
    Tool,
    ToolContext,
    ToolError,
    ToolOutcome,
    default_error_mapper,
    run_tool,
    tool,
    visible_tools,
)

__all__ = [
    "CAPABILITIES",
    "CONFIRM_TTL_SECONDS",
    "AuditEntry",
    "AuthFailure",
    "BearerAuth",
    "Input",
    "Prompt",
    "PromptArgument",
    "PromptRegistry",
    "Resource",
    "ResourceForbidden",
    "ResourceNotFound",
    "ResourceRegistry",
    "ResourceTemplate",
    "Risk",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolOutcome",
    "ToolkitMcp",
    "default_error_mapper",
    "mcp_name",
    "run_tool",
    "tool",
    "visible_tools",
]
