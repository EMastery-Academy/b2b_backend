"""Overlay of admin-managed runtime settings on top of the environment.

Port of the B2C backend's ``app/core/settings_runtime.py`` without the secrets store:
the process starts from ``.env`` / process environment (``Settings``) and this module
layers the non-secret values stored in ``crm.app_settings`` on top.

Precedence: **stored value > process env > .env file > code default**, for the keys
listed in :mod:`app.core.settings_registry` only. Everything else is untouched.

The overlay mutates the cached ``Settings`` singleton in place (the same object every
dependency and adapter holds), so a change takes effect on the next attribute read.
Writes publish ``settings:runtime:changed`` on Redis; every process also refreshes on a
TTL (``SETTINGS_RUNTIME_REFRESH_SECONDS``) so a missed message or a Redis outage still
converges.

Failure policy: the store never breaks startup or a request. A missing migration, an
unreachable database or invalid stored values are logged, surfaced through
:attr:`SettingsRuntime.status` (``store`` in the API) and the process keeps running on
the last good overlay (env values at startup).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.core.redis import publish_event, redis_client
from app.core.settings_registry import SETTINGS, default_of, normalize_input

logger = logging.getLogger("app.settings.runtime")

CHANGED_CHANNEL = "settings:runtime:changed"


class SettingsStoreError(RuntimeError):
    """The settings store could not be read or is not ready."""

    def __init__(self, message: str, *, missing_migration: bool = False) -> None:
        super().__init__(message)
        self.missing_migration = missing_migration


class SettingsValueStore(Protocol):
    """Reads the stored non-secret values (``crm.app_settings``)."""

    async def load_values(self) -> dict[str, Any]: ...


@dataclass
class RuntimeStatus:
    enabled: bool = True
    db: str = "disabled"  # ok | error | migration_missing | disabled
    error: str | None = None
    loaded_at: datetime | None = None
    applied: int = 0
    invalid: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        # Same keys as B2C; this backend has no secrets store.
        return {
            "enabled": self.enabled,
            "db": self.db,
            "secrets": "disabled",
            "secrets_backend": "none",
            "secrets_id": None,
            "error": self.error,
            "loaded_at": self.loaded_at.isoformat() if self.loaded_at else None,
            "applied": self.applied,
            "invalid": dict(self.invalid),
        }


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SettingsRuntime:
    """Singleton overlaying stored values on the cached settings instance."""

    def __init__(self) -> None:
        self._repository: SettingsValueStore | None = None
        self._stored: dict[str, Any] = {}
        self._invalid: dict[str, str] = {}
        self._status = RuntimeStatus()
        self._lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[None] | None = None
        self._subscriber_task: asyncio.Task[None] | None = None

    # -- wiring ------------------------------------------------------------------

    def configure(self, repository: SettingsValueStore | None) -> None:
        self._repository = repository

    @property
    def configured(self) -> bool:
        return self._repository is not None

    def reset(self) -> None:
        """Drop the store and snapshots (tests, and a hard re-bootstrap)."""
        self._repository = None
        self._stored = {}
        self._invalid = {}
        self._status = RuntimeStatus()
        self._lock = asyncio.Lock()

    @property
    def status(self) -> RuntimeStatus:
        return self._status

    # -- reads -------------------------------------------------------------------

    def stored_value(self, key: str) -> Any:
        return self._stored.get(key)

    def has_stored_value(self, key: str) -> bool:
        return key in self._stored

    def source_of(self, key: str) -> str:
        """``admin`` when an override exists, ``env`` when the env layers set it, else ``default``."""
        if key in self._stored:
            return "admin"
        spec = SETTINGS.get(key)
        if spec is None:
            return "default"
        if os.environ.get(spec.key) not in (None, ""):
            return "env"
        try:
            live = getattr(get_settings(), spec.field)
        except AttributeError:
            return "env"
        return "env" if live != default_of(key) else "default"

    def pending_restart(self, key: str) -> bool:
        spec = SETTINGS.get(key)
        if spec is None or spec.applies != "restart" or key not in self._stored:
            return False
        return getattr(get_settings(), spec.field, None) != self._stored[key]

    def invalid_reason(self, key: str) -> str | None:
        return self._invalid.get(key)

    # -- loading -----------------------------------------------------------------

    async def bootstrap(self) -> None:
        if not get_settings().settings_runtime_enabled:
            self._status = RuntimeStatus(enabled=False)
            return
        if not self.configured:
            self._status = RuntimeStatus(enabled=True, db="disabled")
            return
        await self.refresh(startup=True)

    async def refresh(self, *, startup: bool = False) -> None:
        if not get_settings().settings_runtime_enabled or not self.configured:
            return
        async with self._lock:
            repository = self._repository
            assert repository is not None
            try:
                stored = _normalize_stored(await repository.load_values())
            except Exception as exc:  # noqa: BLE001 - the store must never break boot or requests
                missing = isinstance(exc, SettingsStoreError) and exc.missing_migration
                logger.warning("settings_store_load_failed", extra={"error": str(exc)[:200]})
                # Keep the last good overlay; never flap back to env values on a blip.
                self._status = RuntimeStatus(
                    enabled=True,
                    db="migration_missing" if missing else "error",
                    error=str(exc)[:500] or type(exc).__name__,
                    loaded_at=self._status.loaded_at,
                    applied=0,
                    invalid=dict(self._invalid),
                )
                return

            previously_applied = set(self._stored)
            self._stored = stored
            self._invalid = {}
            applied = self._apply(stored, startup=startup, previously_applied=previously_applied)
            self._status = RuntimeStatus(
                enabled=True,
                db="ok",
                loaded_at=_now(),
                applied=applied,
                invalid=dict(self._invalid),
            )

    # -- apply -------------------------------------------------------------------

    def _apply(
        self,
        stored: dict[str, Any],
        *,
        startup: bool,
        previously_applied: set[str] | None = None,
    ) -> int:
        """Validate and copy the overlay onto the cached Settings instance.

        Keys that were applied before but are no longer stored are reset to the env value
        from a fresh base, so removing the last override really reverts it.
        """
        previous = previously_applied or set()
        if not stored and not previous:
            return 0
        try:
            base = Settings()
        except Exception:  # noqa: BLE001 - the process already booted with cached env values
            logger.exception("settings_overlay_base_failed")
            return 0

        effective = {
            key: value
            for key, value in stored.items()
            if key in SETTINGS and not SETTINGS[key].secret
        }
        field_to_key = _key_by_input()
        invalid: dict[str, str] = {}
        candidate: Settings | None = None
        payload = _base_payload(base)

        for _ in range(6):
            merged = dict(payload)
            for key, value in effective.items():
                merged[_input_key(SETTINGS[key].field)] = value
            try:
                candidate = Settings.model_validate(merged)
                break
            except ValidationError as exc:
                bad_fields = {str(error["loc"][0]) for error in exc.errors() if error.get("loc")}
                dropped = False
                for field_name in bad_fields:
                    key = field_to_key.get(field_name)
                    if key is None or key not in effective:
                        continue
                    invalid[key] = _first_message(exc, field_name)
                    effective.pop(key)
                    dropped = True
                if not dropped:
                    logger.warning("settings_overlay_validation_failed", extra={"fields": sorted(bad_fields)})
                    break
        self._invalid = invalid
        if candidate is None:
            return 0

        live = get_settings()
        applied = 0
        for key in set(effective) | previous:
            spec = SETTINGS.get(key)
            if spec is None:
                continue
            if not startup and spec.applies == "restart":
                continue
            setattr(live, spec.field, getattr(candidate, spec.field))
            applied += 1
        if invalid:
            logger.warning("settings_overlay_invalid_values", extra={"keys": sorted(invalid)})
        return applied

    # -- fan-out -----------------------------------------------------------------

    async def publish_changed(self, *, keys: list[str]) -> None:
        await publish_event(
            get_settings().redis_url,
            CHANGED_CHANNEL,
            json.dumps({"keys": keys, "at": _now().isoformat()}),
        )

    async def start_refresher(self) -> None:
        settings = get_settings()
        if not settings.settings_runtime_enabled or not self.configured:
            return
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(
                self._refresh_loop(settings.settings_runtime_refresh_seconds),
                name="settings-runtime-refresher",
            )
        if self._subscriber_task is None or self._subscriber_task.done():
            self._subscriber_task = asyncio.create_task(
                self._subscribe_loop(settings.redis_url), name="settings-runtime-subscriber"
            )

    async def stop(self) -> None:
        tasks = [task for task in (self._refresh_task, self._subscriber_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._refresh_task = None
        self._subscriber_task = None

    async def _refresh_loop(self, interval: int) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a refresh failure must not kill the loop
                logger.exception("settings_runtime_refresh_failed")

    async def _subscribe_loop(self, redis_url: str) -> None:
        while True:
            try:
                pubsub = redis_client(redis_url).pubsub()
                await pubsub.subscribe(CHANGED_CHANNEL)
                try:
                    async for message in pubsub.listen():
                        if message.get("type") != "message":
                            continue
                        try:
                            await self.refresh()
                        except Exception:  # noqa: BLE001
                            logger.exception("settings_runtime_message_refresh_failed")
                finally:
                    await pubsub.aclose()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - Redis is optional; the TTL refresh converges
                await asyncio.sleep(30)


def _input_key(field_name: str) -> str:
    """The key pydantic expects for a field: its validation alias, else the field name."""
    alias = Settings.model_fields[field_name].validation_alias
    return alias if isinstance(alias, str) and alias else field_name


def _base_payload(base: Settings) -> dict[str, Any]:
    return {_input_key(name): getattr(base, name) for name in Settings.model_fields}


def _key_by_input() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for key, spec in SETTINGS.items():
        mapping[_input_key(spec.field)] = key
        mapping[spec.field] = key
    return mapping


def validate_values(values: dict[str, Any]) -> tuple[Settings | None, dict[str, str]]:
    """Validate submitted values against the Settings model (field constraints included).

    Returns ``(candidate, {})`` when every value is valid, or ``(None, errors)`` with one
    message per failing key.
    """
    field_to_key = _key_by_input()
    merged = _base_payload(Settings())
    for key, value in values.items():
        spec = SETTINGS.get(key)
        if spec is not None:
            merged[_input_key(spec.field)] = value
    try:
        return Settings.model_validate(merged), {}
    except ValidationError as exc:
        errors: dict[str, str] = {}
        for error in exc.errors():
            loc = error.get("loc") or ()
            key = field_to_key.get(str(loc[0])) if loc else None
            if key is None:
                continue
            errors[key] = "Invalid value." if SETTINGS[key].secret else str(error.get("msg", "Invalid value."))[:200]
        if not errors:
            errors["_"] = "Invalid configuration"
        return None, errors


def _first_message(exc: ValidationError, field_name: str) -> str:
    for error in exc.errors():
        loc = error.get("loc") or ()
        if loc and str(loc[0]) == field_name:
            return str(error.get("msg", "Invalid value."))[:200]
    return "Invalid value."


def _normalize_stored(values: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in values.items():
        spec = SETTINGS.get(key)
        if spec is None or spec.secret or value is None:
            continue
        try:
            normalized[key] = normalize_input(spec, value)
        except Exception:  # noqa: BLE001 - validation reports it on apply
            normalized[key] = value
    return normalized


settings_runtime = SettingsRuntime()


__all__ = [
    "CHANGED_CHANNEL",
    "RuntimeStatus",
    "SettingsRuntime",
    "SettingsStoreError",
    "SettingsValueStore",
    "settings_runtime",
    "validate_values",
]
