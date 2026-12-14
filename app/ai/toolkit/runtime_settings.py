"""Runtime settings (`/admin/settings/integrations`): the dashboard's Settings page, as tools.

Reads list every managed setting with its effective value and source. **Secret values are never
returned** (null, with `is_set`), and this backend keeps secrets in the environment only: no tool and
no route can read, set or rotate one. Non-secret changes apply without a redeploy and change live
behaviour, so updating and reverting are PUBLISH and two steps (dry run → confirm_token).
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.ai.toolkit._routes import fingerprint, tool_error
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import INTEGRATIONS_ADMIN, INTEGRATIONS_READ

READ = (INTEGRATIONS_READ, INTEGRATIONS_ADMIN)
WRITE = (INTEGRATIONS_ADMIN,)


def service(ctx: ToolContext) -> Any:
    from app.core.settings_runtime import settings_runtime
    from app.modules.identity.application.services import AuditService
    from app.modules.identity.infrastructure.repositories import SQLIdentityRepository
    from app.platform.settings_store import RuntimeSettingsService, SQLAppSettingsRepository

    return RuntimeSettingsService(repository=SQLAppSettingsRepository(), runtime=settings_runtime,
                                  settings=get_settings(), audit=AuditService(SQLIdentityRepository(ctx.session)))


def _enabled() -> None:
    if not get_settings().settings_runtime_enabled:
        raise ToolError("unavailable", "Runtime settings are switched off (SETTINGS_RUNTIME_ENABLED=false)")


def masked(entry: dict[str, Any]) -> dict[str, Any]:
    """One setting as tools show it: secrets never carry a value, default or fingerprint."""
    out = {key: entry.get(key) for key in ("key", "group", "label", "kind", "secret", "applies", "worker_restart",
                                          "danger", "choices", "hint", "value", "is_set", "source", "default",
                                          "updated_at", "updated_by_email", "pending_restart", "invalid_reason")}
    if entry.get("secret"):
        out["value"] = None
        out["default"] = None
    return out


def _error(exc: Exception) -> Exception:
    """Settings errors → tool errors, mapped like the route; anything else unchanged."""
    from app.platform.settings_router import _http

    try:
        return tool_error(_http(exc))
    except Exception:  # noqa: BLE001 - `_http` re-raises what it does not map
        return exc


async def overview(ctx: ToolContext) -> dict[str, Any]:
    _enabled()
    try:
        return await service(ctx).overview()
    except Exception as exc:  # noqa: BLE001
        raise _error(exc) from exc


def entries(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["key"]: entry for group in data["groups"] for entry in group["entries"]}


class ListIn(Input):
    group: str | None = Field(default=None, max_length=40, description="Only this group id")
    key: str | None = Field(default=None, max_length=80, description="Only this setting")


@tool("settings.list", title="Runtime settings", scopes=READ)
async def list_settings(ctx: ToolContext, data: ListIn) -> dict[str, Any]:
    """Every managed setting (feature switches, schedules, recipients, provider ids) with its effective
    value, where it comes from (env or dashboard override) and whether a change needs a worker restart.
    Secrets show only `is_set`."""
    raw = await overview(ctx)
    groups = []
    for group in raw["groups"]:
        if data.group and group["id"] != data.group:
            continue
        items = [masked(entry) for entry in group["entries"] if not data.key or entry["key"] == data.key]
        if items:
            groups.append({"id": group["id"], "label": group["label"], "entries": items})
    return {"groups": groups, "store": raw.get("store")}


class UpdateIn(Input):
    values: dict[str, Any] = Field(min_length=1, max_length=30, description="SETTING_KEY -> value (non-secret only)")
    dry_run: bool = True
    confirm_token: str | None = None


async def apply_values(ctx: ToolContext, values: dict[str, Any], *, dry_run: bool, confirm_token: str | None,
                       target: str) -> dict[str, Any]:
    """Shared by settings.update and the automation switches: diff, two steps, then the service."""
    current = entries(await overview(ctx))
    unknown = sorted(key for key in values if key not in current)
    if unknown:
        raise ToolError("invalid_input", f"Not managed settings: {', '.join(unknown)}")
    secrets = sorted(key for key in values if current[key].get("secret"))
    if secrets:
        raise ToolError("forbidden", f"{', '.join(secrets)} are secrets: they are set in the server environment, "
                                     "never through AI tools")
    changes = [{"key": key, "from": current[key].get("value"), "to": value,
                "applies": current[key].get("applies"), "danger": current[key].get("danger")}
               for key, value in sorted(values.items())]
    revision = fingerprint(target, *[f"{c['key']}={c['from']}->{c['to']}" for c in changes])
    if dry_run:
        return {"dry_run": True, "changes": changes, "confirm_token": ctx.confirm_token(target, revision)}
    ctx.check_confirm(confirm_token, target, revision)
    try:
        result = await service(ctx).update_values(values, actor=ctx.user)
    except Exception as exc:  # noqa: BLE001 - mapped like the route
        raise _error(exc) from exc
    ctx.record("settings.updated", "app_setting", ",".join(result["updated"])[:200], None, {"changes": changes})
    return {"updated": result["updated"], "restart_required": result.get("restart_required", []), "changes": changes}


@tool("settings.update", title="Change runtime settings", scopes=WRITE, risk=Risk.PUBLISH)
async def update(ctx: ToolContext, data: UpdateIn) -> dict[str, Any]:
    """Change non-secret settings (validated together, all or nothing); they apply without a redeploy.
    Two steps: dry_run=true shows each change from → to and a confirm_token; then confirm."""
    return await apply_values(ctx, data.values, dry_run=data.dry_run, confirm_token=data.confirm_token,
                              target="settings:update")


class RevertIn(Input):
    key: str = Field(min_length=2, max_length=80)
    dry_run: bool = True
    confirm_token: str | None = None


@tool("settings.revert", title="Revert a setting to its environment value", scopes=WRITE, risk=Risk.PUBLISH)
async def revert(ctx: ToolContext, data: RevertIn) -> dict[str, Any]:
    """Drop the dashboard override of one setting so the environment value applies again. Two steps."""
    current = entries(await overview(ctx)).get(data.key)
    if current is None:
        raise ToolError("not_found", f"{data.key} is not a managed setting")
    target = f"settings:revert:{data.key}"
    revision = fingerprint(target, current.get("value"), current.get("source"))
    if data.dry_run:
        return {"dry_run": True, "key": data.key, "current": masked(current)["value"], "source": current.get("source"),
                "confirm_token": ctx.confirm_token(target, revision)}
    ctx.check_confirm(data.confirm_token, target, revision)
    try:
        await service(ctx).delete_override(data.key, actor=ctx.user)
    except Exception as exc:  # noqa: BLE001
        raise _error(exc) from exc
    ctx.record("settings.reverted", "app_setting", data.key, None, None)
    return {"key": data.key, "reverted": True}
