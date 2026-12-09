"""Runtime settings store (app/core/settings_registry.py, settings_runtime.py, app/platform/settings_*):
registry integrity, validation, overlay precedence/revert and the admin API's auth and shapes."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.core import settings_runtime as runtime_module
from app.core.config import Settings, get_settings
from app.core.settings_registry import GROUPS, SETTINGS, InvalidSetting, normalize_input
from app.core.settings_runtime import SettingsRuntime, SettingsStoreError
from app.modules.identity.domain.models import AdminUser
from app.modules.identity.presentation.dependencies import get_current_admin
from app.platform import settings_router
from app.platform.settings_store import RuntimeSettingsService, StoredSetting

pytestmark = pytest.mark.anyio


class MemoryRepo:
    def __init__(self, values: dict[str, Any] | None = None, *, error: Exception | None = None) -> None:
        self.values = dict(values or {})
        self.error = error

    async def load_all(self) -> dict[str, StoredSetting]:
        if self.error:
            raise self.error
        now = datetime(2026, 12, 9, tzinfo=UTC)
        return {k: StoredSetting(k, v, None, "ops@example.com", now) for k, v in self.values.items()}

    async def load_values(self) -> dict[str, Any]:
        return {k: e.value for k, e in (await self.load_all()).items()}

    async def upsert_many(self, values, *, admin_user_id, admin_email) -> None:
        if self.error:
            raise self.error
        self.values.update(values)

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)


class MemoryAudit:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    async def record(self, **kwargs) -> None:
        self.rows.append(kwargs)


@pytest.fixture(autouse=True)
def restore_settings(monkeypatch):
    """The overlay mutates the cached Settings singleton: put every registry field back."""
    live = get_settings()
    snapshot = {spec.field: getattr(live, spec.field) for spec in SETTINGS.values()}

    async def no_publish(*_args, **_kwargs):
        return True

    monkeypatch.setattr(runtime_module, "publish_event", no_publish)
    yield
    for field_name, value in snapshot.items():
        setattr(live, field_name, value)


def _runtime(repo: MemoryRepo) -> SettingsRuntime:
    runtime = SettingsRuntime()
    runtime.configure(repo)
    return runtime


# ---------------------------------------------------------------------- registry


def test_every_registry_key_exists_on_settings() -> None:
    assert {g.id for g in GROUPS} == {"crm.bitrix", "crm.sendpulse", "crm.activecampaign"}
    for key, spec in SETTINGS.items():
        assert spec.field in Settings.model_fields, key
        assert spec.group in {g.id for g in GROUPS}
    assert "CRM_TEST_RECIPIENTS" in SETTINGS and not SETTINGS["CRM_TEST_RECIPIENTS"].secret
    assert SETTINGS["BITRIX24_WEBHOOK_URL"].secret
    # bootstrap keys are never managed
    assert "CRM_DATABASE_URL" not in SETTINGS and "REDIS_URL" not in SETTINGS


def test_unknown_key_fails_the_import_time_check(monkeypatch) -> None:
    from app.core import settings_registry as registry

    monkeypatch.setitem(registry._PLAIN, "crm.bitrix", (*registry._PLAIN["crm.bitrix"], "CRM_NOT_A_FIELD"))
    with pytest.raises(RuntimeError, match="CRM_NOT_A_FIELD"):
        registry._build()


def test_normalize_input_kinds() -> None:
    assert normalize_input(SETTINGS["CRM_ENABLED"], "on") is True
    assert normalize_input(SETTINGS["CRM_WHATSAPP_POLL_SECONDS"], "120") == 120
    assert normalize_input(SETTINGS["BITRIX24_TIMEOUT_SECONDS"], "2.5") == 2.5
    with pytest.raises(InvalidSetting):
        normalize_input(SETTINGS["CRM_ENABLED"], "maybe")
    with pytest.raises(InvalidSetting):
        normalize_input(SETTINGS["CRM_WHATSAPP_POLL_SECONDS"], "1.5")


# ---------------------------------------------------------------------- service


async def test_update_is_all_or_nothing_with_per_key_errors() -> None:
    repo = MemoryRepo()
    service = RuntimeSettingsService(repository=repo, runtime=_runtime(repo), settings=get_settings())
    with pytest.raises(Exception) as caught:
        await service.update_values(
            {
                "CRM_TEST_RECIPIENTS": "a@example.com",
                "CRM_WHATSAPP_POLL_SECONDS": "10",  # Settings has ge=60
                "CRM_ENABLED": "maybe",
                "REDIS_URL": "redis://x",
                "SEND_PULSE_API_KEY": "s3cret",
            },
            actor=None,
        )
    errors = caught.value.errors
    assert set(errors) == {"CRM_ENABLED", "REDIS_URL", "SEND_PULSE_API_KEY"}  # normalize pass first
    assert repo.values == {}

    with pytest.raises(Exception) as caught:
        await service.update_values({"CRM_WHATSAPP_POLL_SECONDS": "10", "CRM_TEST_RECIPIENTS": "x"}, actor=None)
    assert set(caught.value.errors) == {"CRM_WHATSAPP_POLL_SECONDS"}
    assert repo.values == {}


async def test_overlay_precedence_and_revert() -> None:
    live = get_settings()
    env_value = live.crm_test_recipients
    repo = MemoryRepo()
    runtime = _runtime(repo)
    audit = MemoryAudit()
    service = RuntimeSettingsService(repository=repo, runtime=runtime, settings=live, audit=audit)
    await runtime.bootstrap()
    assert runtime.status.db == "ok"

    result = await service.update_values({"CRM_TEST_RECIPIENTS": "qa@example.com", "CRM_ENABLED": True}, actor=None)
    assert result == {"updated": ["CRM_ENABLED", "CRM_TEST_RECIPIENTS"], "restart_required": []}
    assert live.crm_test_recipients == "qa@example.com" and live.crm_enabled is True
    assert runtime.source_of("CRM_TEST_RECIPIENTS") == "admin"
    assert [row["action"] for row in audit.rows] == ["settings.updated", "settings.updated"]

    await service.delete_override("CRM_TEST_RECIPIENTS", actor=None)
    assert live.crm_test_recipients == env_value
    assert runtime.source_of("CRM_TEST_RECIPIENTS") != "admin"
    assert live.crm_enabled is True  # the other override stays


async def test_invalid_stored_value_is_reported_not_applied() -> None:
    live = get_settings()
    before = live.crm_whatsapp_poll_seconds
    runtime = _runtime(MemoryRepo({"CRM_WHATSAPP_POLL_SECONDS": 5, "CRM_EMAIL_FROM_NAME": "Ops"}))
    await runtime.bootstrap()
    assert live.crm_whatsapp_poll_seconds == before
    assert live.crm_email_from_name == "Ops"
    assert "CRM_WHATSAPP_POLL_SECONDS" in runtime.status.invalid


async def test_store_failure_keeps_last_overlay_and_reports() -> None:
    live = get_settings()
    repo = MemoryRepo({"CRM_EMAIL_FROM_NAME": "Ops"})
    runtime = _runtime(repo)
    await runtime.bootstrap()
    repo.error = SettingsStoreError("crm.app_settings does not exist", missing_migration=True)
    await runtime.refresh()
    assert runtime.status.db == "migration_missing" and runtime.status.error
    assert live.crm_email_from_name == "Ops"

    fresh = _runtime(MemoryRepo(error=RuntimeError("db down")))
    await fresh.bootstrap()  # never raises
    assert fresh.status.db == "error"


# ---------------------------------------------------------------------- router


def _app(scopes: frozenset[str], repo: MemoryRepo) -> FastAPI:
    app = FastAPI()
    app.include_router(settings_router.router)
    admin = AdminUser(uuid4(), "ops@example.com", "Ops", "active", scopes)
    runtime = _runtime(repo)
    app.dependency_overrides[get_current_admin] = lambda: admin
    app.dependency_overrides[settings_router.get_runtime_settings_service] = lambda: RuntimeSettingsService(
        repository=repo, runtime=runtime, settings=get_settings(), audit=MemoryAudit()
    )
    return app


async def _call(app: FastAPI, method: str, path: str, **kwargs) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        return await http.request(method, path, **kwargs)


BASE = "/admin/settings/integrations"


async def test_overview_shape_and_read_scope() -> None:
    repo = MemoryRepo({"CRM_TEST_RECIPIENTS": "qa@example.com"})
    res = await _call(_app(frozenset({"integrations:read"}), repo), "GET", BASE)
    assert res.status_code == 200
    body = res.json()
    assert set(body) == {"groups", "store", "vault"}
    assert body["vault"] == {"configured": False, "reveal_enabled": False, "ttl_seconds": 0, "max_attempts": 0}
    assert {"enabled", "db", "secrets", "secrets_backend", "applied", "invalid"} <= set(body["store"])
    assert [g["id"] for g in body["groups"]] == ["crm.bitrix", "crm.sendpulse", "crm.activecampaign"]
    entries = {e["key"]: e for g in body["groups"] for e in g["entries"]}
    assert entries["CRM_TEST_RECIPIENTS"]["value"] == "qa@example.com"
    assert entries["CRM_TEST_RECIPIENTS"]["updated_by_email"] == "ops@example.com"
    secret = entries["SEND_PULSE_API_KEY"]
    assert secret["secret"] is True and secret["value"] is None and secret["default"] is None


async def test_scopes_enforced() -> None:
    repo = MemoryRepo()
    assert (await _call(_app(frozenset({"crm:read"}), repo), "GET", BASE)).status_code == 403
    reader = _app(frozenset({"integrations:read"}), repo)
    res = await _call(reader, "PUT", BASE, json={"values": {"CRM_TEST_RECIPIENTS": "x"}})
    assert res.status_code == 403
    assert (await _call(reader, "DELETE", f"{BASE}/CRM_TEST_RECIPIENTS")).status_code == 403


async def test_put_and_delete_via_api() -> None:
    repo = MemoryRepo()
    app = _app(frozenset({"integrations:admin"}), repo)
    res = await _call(app, "PUT", BASE, json={"values": {"CRM_TEST_RECIPIENTS": "qa@example.com"}})
    assert res.status_code == 200
    assert res.json() == {"updated": ["CRM_TEST_RECIPIENTS"], "restart_required": [], "fingerprints": None}
    assert get_settings().crm_test_recipients == "qa@example.com"

    bad = await _call(app, "PUT", BASE, json={"values": {"CRM_ENABLED": "maybe", "CRM_TEST_RECIPIENTS": "y"}})
    assert bad.status_code == 422
    assert bad.json() == {"detail": {"errors": {"CRM_ENABLED": "Expected true or false."}}}
    assert repo.values == {"CRM_TEST_RECIPIENTS": "qa@example.com"}

    assert (await _call(app, "DELETE", f"{BASE}/CRM_TEST_RECIPIENTS")).status_code == 204
    assert repo.values == {}
    assert (await _call(app, "DELETE", f"{BASE}/CRM_TEST_RECIPIENTS")).status_code == 404
    assert (await _call(app, "DELETE", f"{BASE}/SEND_PULSE_API_KEY")).status_code == 422


async def test_store_unavailable_maps_to_503_on_write_but_listing_still_works() -> None:
    repo = MemoryRepo(error=SettingsStoreError("The settings store is unavailable"))
    app = _app(frozenset({"integrations:admin"}), repo)
    assert (await _call(app, "GET", BASE)).status_code == 200
    res = await _call(app, "PUT", BASE, json={"values": {"CRM_TEST_RECIPIENTS": "x"}})
    assert res.status_code == 503


async def test_kill_switch_hides_the_surface() -> None:
    live = get_settings()
    live.settings_runtime_enabled = False
    try:
        res = await _call(_app(frozenset({"integrations:admin"}), MemoryRepo()), "GET", BASE)
        assert res.status_code == 404
    finally:
        live.settings_runtime_enabled = True
