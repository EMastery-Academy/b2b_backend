"""Discovery: who am I, what can this token do."""

from __future__ import annotations

from typing import Any

from app.ai.toolkit.base import TOOLKIT, Input, ToolContext, tool
from app.modules.identity.domain.scopes import AI_USE


class WhoAmIIn(Input):
    pass


@tool("session.whoami", title="Who am I", scopes=(AI_USE,))
async def whoami(ctx: ToolContext, data: WhoAmIIn) -> dict[str, Any]:
    """The admin behind this token, the token's scopes and capabilities, and how many tools it can call."""
    visible = [item.name for item in TOOLKIT.values() if ctx.granted(item.scopes)
               and (not item.capability or ctx.has_capability(item.capability))]
    return {
        "admin": {"id": str(ctx.admin.admin_user_id), "email": ctx.admin.email, "name": ctx.admin.full_name},
        "admin_scopes": sorted(ctx.admin.scopes),
        "token_scopes": sorted(ctx.token_scopes or []),
        "capabilities": sorted(ctx.capabilities),
        "groups": sorted(ctx.groups),
        "tools_available": len(visible),
    }
