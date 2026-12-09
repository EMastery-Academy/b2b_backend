"""Admin runtime settings: storage (``crm.app_settings``), the admin service and boot wiring.

Non-secret subset of the B2C settings module (``app/modules/settings``): same overview
payload, same all-or-nothing validation, no secrets store, vault, reveal or probes.
Secret keys appear read-only in the overview (value null, ``is_set``, ``source``); the
environment stays their only source.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import build_async_engine, get_async_engine
from app.core.settings_registry import (
    GROUPS,
    IMMUTABLE_KEYS,
    SETTINGS,
    InvalidSetting,
    SettingSpec,
    default_of,
    normalize_input,
)
from app.core.settings_runtime import SettingsRuntime, SettingsStoreError, settings_runtime, validate_values

logger = logging.getLogger("app.settings.store")

ENTITY_TYPE = "app_setting"
MIGRATION = "migrations/20270211_crm_app_settings.sql"


# --- domain -------------------------------------------------------------------------


class SettingsError(Exception):
    """Base class for settings failures a route maps to a 4xx."""


class SettingNotEditable(SettingsError):
    """Unknown key, immutable bootstrap key, or a secret (secrets are env-only here)."""


class SettingNotFound(SettingsError):
    """No stored value exists for the key."""


class SettingsValidationError(SettingsError):
    """One or more submitted values are invalid; nothing was written."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("Some settings are invalid")
        self.errors = errors


@dataclass(frozen=True)
class StoredSetting:
    key: str
    value: Any | None
    updated_by: UUID | None
    updated_by_email: str | None
    updated_at: datetime | None


class AppSettingsRepositoryPort(Protocol):
    async def load_all(self) -> dict[str, StoredSetting]: ...

    async def load_values(self) -> dict[str, Any]: ...

    async def upsert_many(
        self, values: Mapping[str, Any], *, admin_user_id: UUID | None, admin_email: str | None
    ) -> None: ...

    async def delete(self, key: str) -> None: ...


class AuditPort(Protocol):
    async def record(self, **kwargs: Any) -> None: ...


# --- storage ------------------------------------------------------------------------


@lru_cache
def settings_engine() -> AsyncEngine:
    """Same database as the rest of the ``crm`` schema (``CRM_DATABASE_URL`` moves it)."""
    settings = get_settings()
    if settings.crm_database_url:
        return build_async_engine(settings, url=settings.crm_database_url)
    return get_async_engine()


SessionFactory = Callable[[], AsyncSession]

_SELECT = "SELECT setting_key, value_json, updated_by, updated_by_email, updated_at FROM crm.app_settings"


class SQLAppSettingsRepository:
    """A session per call keeps the runtime refresher independent of requests."""

    def __init__(self, session_factory: SessionFactory | None = None) -> None:
        self._session_factory = session_factory or (lambda: AsyncSession(settings_engine()))

    async def load_all(self) -> dict[str, StoredSetting]:
        try:
            async with self._session_factory() as session:
                rows = (await session.execute(text(_SELECT))).mappings().all()
        except Exception as exc:  # noqa: BLE001 - translated to a store error
            raise _translate(exc) from exc
        return {str(row["setting_key"]): _row(row) for row in rows}

    async def load_values(self) -> dict[str, Any]:
        return {key: entry.value for key, entry in (await self.load_all()).items() if entry.value is not None}

    async def upsert_many(
        self, values: Mapping[str, Any], *, admin_user_id: UUID | None, admin_email: str | None
    ) -> None:
        """Every value in one transaction: all of them are stored or none."""
        try:
            async with self._session_factory() as session:
                try:
                    for key, value in values.items():
                        await session.execute(
                            text(
                                """
                                MERGE crm.app_settings WITH (HOLDLOCK) AS target
                                USING (SELECT :key AS setting_key) AS source
                                    ON target.setting_key = source.setting_key
                                WHEN MATCHED THEN UPDATE SET
                                    value_json = :value_json, updated_by = :updated_by,
                                    updated_by_email = :updated_by_email, updated_at = SYSUTCDATETIME()
                                WHEN NOT MATCHED THEN INSERT
                                    (setting_key, value_json, updated_by, updated_by_email, updated_at)
                                    VALUES (:key, :value_json, :updated_by, :updated_by_email, SYSUTCDATETIME());
                                """
                            ),
                            {
                                "key": key,
                                "value_json": json.dumps(_jsonable(value), ensure_ascii=False),
                                "updated_by": str(admin_user_id) if admin_user_id else None,
                                "updated_by_email": admin_email,
                            },
                        )
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from exc

    async def delete(self, key: str) -> None:
        try:
            async with self._session_factory() as session:
                await session.execute(text("DELETE FROM crm.app_settings WHERE setting_key = :key"), {"key": key})
                await session.commit()
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from exc


def _row(row: Any) -> StoredSetting:
    raw = row["value_json"]
    value: Any | None = None
    if raw not in (None, ""):
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
    updated_by = row["updated_by"]
    if updated_by is not None and not isinstance(updated_by, UUID):
        try:
            updated_by = UUID(str(updated_by))
        except ValueError:
            updated_by = None
    return StoredSetting(
        key=str(row["setting_key"]),
        value=value,
        updated_by=updated_by,
        updated_by_email=row["updated_by_email"],
        updated_at=row["updated_at"],
    )


def _translate(exc: Exception) -> SettingsStoreError:
    if isinstance(exc, SettingsStoreError):
        return exc
    message = str(getattr(exc, "orig", exc)).lower()
    if "invalid object name" in message and "app_settings" in message:
        return SettingsStoreError(f"crm.app_settings does not exist; apply {MIGRATION}", missing_migration=True)
    logger.warning("settings_store_unavailable", extra={"error": f"{type(exc).__name__}: {str(exc)[:200]}"})
    return SettingsStoreError("The settings store is unavailable")


# --- service ------------------------------------------------------------------------


class RuntimeSettingsService:
    def __init__(
        self,
        *,
        repository: AppSettingsRepositoryPort,
        runtime: SettingsRuntime,
        settings: Settings,
        audit: AuditPort | None = None,
    ) -> None:
        self._repository = repository
        self._runtime = runtime
        self._settings = settings
        self._audit = audit

    async def overview(self) -> dict[str, Any]:
        stored = await self._load_stored()
        groups = [
            {
                "id": group.id,
                "label": group.label,
                "description": group.description,
                "probe": group.probe,
                "entries": [self._entry(spec, stored) for spec in SETTINGS.values() if spec.group == group.id],
            }
            for group in GROUPS
        ]
        return {
            "groups": groups,
            "store": self._runtime.status.as_dict(),
            # No vault on this backend: secrets are env-only.
            "vault": {"configured": False, "reveal_enabled": False, "ttl_seconds": 0, "max_attempts": 0},
        }

    def _entry(self, spec: SettingSpec, stored: dict[str, StoredSetting]) -> dict[str, Any]:
        stored_entry = stored.get(spec.key)
        if spec.secret:
            value = None
            is_set = bool(getattr(self._settings, spec.field, None))
        else:
            value = (
                stored_entry.value
                if stored_entry is not None and stored_entry.value is not None
                else getattr(self._settings, spec.field, None)
            )
            is_set = True
        return {
            "key": spec.key,
            "field": spec.field,
            "group": spec.group,
            "label": spec.label,
            "kind": spec.kind,
            "secret": spec.secret,
            "applies": spec.applies,
            "worker_restart": spec.worker_restart,
            "danger": spec.danger,
            "deprecated": spec.deprecated,
            "choices": list(spec.choices),
            "hint": spec.hint,
            "value": _jsonable(value),
            "is_set": is_set,
            "source": self._runtime.source_of(spec.key),
            "default": None if spec.secret else _jsonable(default_of(spec.key)),
            "fingerprint": None,
            "updated_at": stored_entry.updated_at if stored_entry else None,
            "updated_by_email": stored_entry.updated_by_email if stored_entry else None,
            "pending_restart": self._runtime.pending_restart(spec.key),
            "invalid_reason": self._runtime.invalid_reason(spec.key),
        }

    async def _load_stored(self) -> dict[str, StoredSetting]:
        try:
            return await self._repository.load_all()
        except SettingsStoreError:
            # Reported through `store`; the listing still renders env values.
            return {}

    async def update_values(self, values: Mapping[str, Any], *, actor: Any) -> dict[str, Any]:
        normalized, errors = _normalize(values)
        if errors:
            raise SettingsValidationError(errors)
        _, invalid = validate_values(normalized)
        if invalid:
            raise SettingsValidationError(invalid)
        stored = await self._load_stored()
        await self._repository.upsert_many(
            normalized,
            admin_user_id=getattr(actor, "admin_user_id", None),
            admin_email=getattr(actor, "email", None),
        )
        for key, value in normalized.items():
            previous = stored.get(key)
            await self._record(
                actor,
                "settings.updated",
                key,
                before={"value": _jsonable(previous.value if previous else None)},
                after={"value": _jsonable(value)},
            )
        await self._after_change(sorted(normalized))
        return {
            "updated": sorted(normalized),
            "restart_required": sorted(key for key in normalized if SETTINGS[key].applies == "restart"),
        }

    async def delete_override(self, key: str, *, actor: Any) -> None:
        spec = SETTINGS.get(key)
        if spec is None or key in IMMUTABLE_KEYS:
            raise SettingNotEditable(f"{key} is not a managed setting")
        if spec.secret:
            raise SettingNotEditable("Secrets are managed in the environment on this backend.")
        stored = await self._repository.load_all()
        previous = stored.get(key)
        if previous is None or previous.value is None:
            raise SettingNotFound(f"{key} has no stored value to revert")
        await self._repository.delete(key)
        await self._after_change([key])
        await self._record(
            actor,
            "settings.reverted",
            key,
            before={"value": _jsonable(previous.value)},
            after={"value": _jsonable(getattr(self._settings, spec.field, None))},
        )

    async def _record(self, actor: Any, action: str, key: str, **changes: Any) -> None:
        if self._audit is None:
            return
        try:
            await self._audit.record(actor=actor, action=action, entity_type=ENTITY_TYPE, entity_id=key, **changes)
        except Exception:  # noqa: BLE001 - the change is stored; the audit row is best effort
            logger.warning("settings_audit_failed", exc_info=True)

    async def _after_change(self, keys: list[str]) -> None:
        await self._runtime.refresh()
        await self._runtime.publish_changed(keys=list(keys))


def _normalize(values: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    if not isinstance(values, Mapping):
        return {}, {"_": "Expected an object of setting keys to values"}
    normalized: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for raw_key, raw in values.items():
        key = str(raw_key)
        spec = SETTINGS.get(key)
        if spec is None or key in IMMUTABLE_KEYS:
            errors[key] = "Unknown or read-only setting."
            continue
        if spec.secret:
            errors[key] = "Secrets are managed in the environment on this backend."
            continue
        if raw is None:
            errors[key] = "Submit a value; use revert to remove an override."
            continue
        try:
            normalized[key] = normalize_input(spec, raw)
        except InvalidSetting as exc:
            errors[key] = exc.message
    if not normalized and not errors:
        errors["_"] = "No values submitted."
    return normalized, errors


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return str(value)


# --- boot ---------------------------------------------------------------------------


async def boot_settings_runtime(*, with_refresher: bool = True) -> None:
    """Wire the overlay and load stored values (API lifespan and the unified worker).

    Never raises: a missing table or an unreachable database is reported in ``store``.
    """
    if not get_settings().settings_runtime_enabled:
        logger.info("settings_runtime_disabled")
        await settings_runtime.bootstrap()
        return
    try:
        settings_runtime.configure(SQLAppSettingsRepository())
        await settings_runtime.bootstrap()
        if with_refresher:
            await settings_runtime.start_refresher()
    except Exception:  # noqa: BLE001 - the store must never block startup
        logger.exception("settings_runtime_bootstrap_failed")


async def shutdown_settings_runtime() -> None:
    try:
        await settings_runtime.stop()
    except Exception:  # noqa: BLE001
        logger.warning("settings_runtime_stop_failed", exc_info=True)


__all__ = [
    "RuntimeSettingsService",
    "SQLAppSettingsRepository",
    "SettingNotEditable",
    "SettingNotFound",
    "SettingsValidationError",
    "StoredSetting",
    "boot_settings_runtime",
    "shutdown_settings_runtime",
]
