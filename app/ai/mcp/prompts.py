"""Prompts (slash commands in MCP clients) for common B2B jobs."""

from __future__ import annotations

from app.core.mcp import Prompt, PromptRegistry

PROMPTS: list[Prompt] = []  # toolkit modules append prompts here at import


def prompts() -> PromptRegistry:
    import app.ai.toolkit  # noqa: F401 - toolkit modules register PROMPTS
    from app.ai.toolkit.base import resource_allowed  # here: toolkit modules import PROMPTS at load

    return PromptRegistry(PROMPTS, allowed=resource_allowed)


__all__ = ["PROMPTS", "prompts"]
