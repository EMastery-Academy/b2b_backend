"""Resources the B2B MCP server exposes: the operations guide and machine-readable references."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.core.mcp import Resource, ResourceRegistry, ResourceTemplate

GUIDE_DIR = Path(__file__).resolve().parents[1] / "guide"
EXTRA: list[Resource] = []  # toolkit modules append reference resources here at import
EXTRA_TEMPLATES: list[ResourceTemplate] = []  # ... and URI templates (b2b://needs/pages/{hash})


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _guide() -> str:
    return (GUIDE_DIR / "operations.md").read_text(encoding="utf-8")


def _tool_directory() -> str:
    from app.ai.toolkit import TOOLKIT

    return _json([
        {"name": item.name, "title": item.title, "group": item.group, "risk": item.risk.value,
         "capability": item.capability, "scopes": list(item.scopes), "description": item.description}
        for item in sorted(TOOLKIT.values(), key=lambda tool: tool.name)
    ])


def _scopes() -> str:
    from app.ai.config import offered_scopes

    return _json({
        "scopes": list(offered_scopes()),
        "gate_scope": "ai:use",
        "full_access_scope": "ai:full_access",
        "no_expiry_scope": "ai:no_expiry",
        "note": "A token acts with the intersection of its scopes and the admin's current scopes.",
    })


def resources() -> ResourceRegistry:
    import app.ai.toolkit  # noqa: F401 - toolkit modules register EXTRA resources
    from app.ai.toolkit.base import resource_allowed  # here: toolkit modules import EXTRA at load

    base = [
        Resource("b2b://guide/operations", "operations-guide", "How to run B2B operations with these tools.",
                 "text/markdown", _guide, title="Operations guide"),
        Resource("b2b://reference/tools", "tool-directory", "Every tool with its risk, capability and scopes.",
                 "application/json", _tool_directory, title="Tool directory"),
        Resource("b2b://reference/scopes", "scopes", "Scopes a token or connection can carry.",
                 "application/json", _scopes, title="Scopes"),
    ]
    return ResourceRegistry([*base, *EXTRA], EXTRA_TEMPLATES, allowed=resource_allowed)


__all__ = ["EXTRA", "EXTRA_TEMPLATES", "resources"]
