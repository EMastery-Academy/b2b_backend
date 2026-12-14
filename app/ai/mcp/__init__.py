"""`mastery-b2b`: B2B operations over MCP at `/mcp`."""

from __future__ import annotations

from typing import Any

__all__ = ["B2BMcp"]


def __getattr__(name: str) -> Any:
    # Lazy: toolkit modules import `app.ai.mcp.prompts` / `.resources` while the toolkit package is
    # still initialising, and the server imports the toolkit, so loading it here would be circular.
    if name == "B2BMcp":
        from app.ai.mcp.server import B2BMcp

        return B2BMcp
    raise AttributeError(name)
