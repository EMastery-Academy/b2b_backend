"""Process settings.

One ``Settings`` object per process (``get_settings``). Platform keys live here; every
business module owns a mixin in ``app/modules/<module>/settings.py`` with only its keys,
composed below. A mixin must not import anything but pydantic: ``core`` stays importable
without loading module code.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.ai.settings import AiSettings
from app.modules.catalog.settings import CatalogSettings
from app.modules.identity.settings import IdentitySettings
from app.modules.integrations.settings import IntegrationsSettings
from app.modules.marketing.settings import MarketingSettings
from app.modules.messaging.settings import MessagingSettings
from app.modules.sales.settings import SalesSettings

LIST_SETTINGS = (
    "cors_allow_origins",
    "cors_allow_methods",
    "cors_allow_headers",
    "cors_expose_headers",
    "trusted_hosts",
    "trusted_proxy_ips",
)


def _settings_config() -> SettingsConfigDict:
    return SettingsConfigDict(
        env_file=os.environ.get("ENV_FILE", ".env"), env_file_encoding="utf-8", extra="ignore"
    )


class PlatformSettings(BaseSettings):
    model_config = _settings_config()

    app_name: str = "Mastery B2B API"
    app_version: str = "0.1.0"
    environment: str = "development"
    debug: bool = False
    api_docs_enabled: bool = Field(default=False, validation_alias="API_DOCS_ENABLED")
    api_v1_prefix: str = "/api/v1"

    # --- Database (SQL Server; own database `mastery_b2b`) ----------------------------
    database_url: str | None = Field(default=None, validation_alias="DATABASE_URL")
    database_driver: str = "ODBC Driver 18 for SQL Server"
    database_host: str = "127.0.0.1"
    database_read_host: str | None = None
    database_port: int = 1433
    database_name: str = "mastery_b2b_dev"
    database_username: str = "sa"
    database_password: str = "YourStrongPassword123!"
    database_encrypt: str = "no"
    database_trust_server_certificate: str = "yes"
    database_echo: bool = False
    database_pool_size: int = Field(default=5, ge=1)
    database_max_overflow: int = Field(default=10, ge=0)
    database_pool_recycle_seconds: int = Field(default=1800, ge=-1)
    database_pool_timeout_seconds: int = Field(default=5, ge=0)
    database_pool_use_lifo: bool = True
    database_connect_timeout_seconds: int = Field(default=15, ge=0)
    database_io_threads: int = Field(default=0, ge=0)
    database_slow_checkout_warning_seconds: float = Field(default=30.0, gt=0)
    database_connection_traceback: bool = False
    app_io_threads: int = Field(default=0, ge=0)

    # --- Logging / observability ------------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = True
    otel_enabled: bool = False
    otel_service_name: str = "mastery-b2b-api"
    otel_exporter_otlp_endpoint: str = "http://alloy:4317"
    otel_traces_sampler_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    metrics_enabled: bool = True
    temporal_metrics_port: int = Field(default=0, ge=0, le=65535)

    # --- HTTP edge --------------------------------------------------------------------
    cors_allow_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"], validation_alias="CORS_ALLOW_ORIGINS"
    )
    cors_allow_methods: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"], validation_alias="CORS_ALLOW_METHODS"
    )
    cors_allow_headers: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"], validation_alias="CORS_ALLOW_HEADERS"
    )
    cors_allow_credentials: bool = Field(default=False, validation_alias="CORS_ALLOW_CREDENTIALS")
    cors_expose_headers: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["X-Request-ID"], validation_alias="CORS_EXPOSE_HEADERS"
    )
    trusted_proxy_ips: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"], validation_alias="TRUSTED_PROXY_IPS"
    )
    trusted_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"], validation_alias="TRUSTED_HOSTS"
    )

    redis_url: str = "redis://127.0.0.1:6381/0"
    # Shared Redis cache for public /b2b/* GETs (app/core/public_cache.py).
    public_cache_enabled: bool = True
    public_cache_ttl_seconds: int = Field(default=300, ge=1)
    public_cache_stale_seconds: int = Field(default=3600, ge=0)
    rate_limit_enabled: bool = True
    rate_limit_default_per_minute: int = 120
    rate_limit_default_per_hour: int = 2000
    rate_limit_catalog_per_minute: int = 240
    rate_limit_catalog_per_hour: int = 5000
    rate_limit_sensitive_per_minute: int = 10
    rate_limit_sensitive_per_hour: int = 100
    # Landing-page intake (leads, visitors, forms): one visitor posts a handful per session.
    rate_limit_intake_per_minute: int = 20
    rate_limit_intake_per_hour: int = 200
    rate_limit_ip_multiplier: int = 10
    client_fingerprint_header: str = "X-Client-Fingerprint"
    behavior_audit_secret: str = "development-behavior-audit-secret"

    # --- Temporal ---------------------------------------------------------------------
    # Local: `temporal server start-dev` (docker-compose service `temporal`, no TLS, no key).
    # Production: Temporal Cloud namespace of its own (never the B2C namespace).
    temporal_endpoint: str | None = None
    temporal_namespace: str | None = None
    temporal_api_key: str | None = None
    temporal_tls: bool = True
    temporal_sales_task_queue: str = "mastery-b2b-sales"
    temporal_marketing_task_queue: str = "mastery-b2b-marketing"
    temporal_messaging_task_queue: str = "mastery-b2b-messaging"
    # Unified worker (`python -m app.worker`): comma list or "all". See app/worker.py.
    worker_modules: str = "all"
    worker_max_concurrent_activities: int = Field(default=10, gt=0)
    worker_graceful_shutdown_seconds: int = Field(default=30, ge=0)

    # --- Platform: outbox -------------------------------------------------------------
    outbox_poll_seconds: float = Field(default=2.0, gt=0)
    outbox_batch_size: int = Field(default=50, ge=1, le=500)
    outbox_max_attempts: int = Field(default=12, ge=1)

    # --- Platform: outbound webhooks (app/platform/webhooks.py) -----------------------
    # Signed POSTs of integration events to subscribed URLs. Kill switch; on by default.
    webhooks_outbound_enabled: bool = True
    # Derives each subscription's signing secret; falls back to IDENTITY_JWT_SECRET.
    webhooks_signing_key: str | None = None
    webhooks_timeout_seconds: float = Field(default=10.0, gt=0, le=60)

    # --- Platform: runtime settings (app/core/settings_runtime.py) --------------------
    # Admin overrides from crm.app_settings layered over env. Kill switch; on by default.
    settings_runtime_enabled: bool = True
    settings_runtime_refresh_seconds: int = Field(default=60, ge=5)

    @field_validator(*LIST_SETTINGS, mode="before")
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped == "":
                return []
            if stripped == "*":
                return ["*"]
            if stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, list):
                    return [item for item in map(_normalize_list_item, parsed) if item]
            return [item for item in map(_normalize_list_item, stripped.split(",")) if item]
        if isinstance(value, list):
            return [item for item in map(_normalize_list_item, value) if item]
        return value

    @property
    def is_development(self) -> bool:
        return self.environment.lower() in {"development", "dev", "local", "test"}

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}

    @property
    def cors_credentials_allowed(self) -> bool:
        return self.cors_allow_credentials and "*" not in self.cors_allow_origins

    def _mssql_url(self, drivername: str) -> str:
        # A userinfo URL (not odbc_connect) so passwords with %, (, + survive encoding.
        from sqlalchemy.engine import URL

        return URL.create(
            drivername,
            username=self.database_username,
            password=self.database_password,
            host=self.database_host,
            port=self.database_port,
            database=self.database_name,
            query={
                "driver": self.database_driver,
                "Encrypt": self.database_encrypt,
                "TrustServerCertificate": self.database_trust_server_certificate,
            },
        ).render_as_string(hide_password=False)

    @property
    def sqlalchemy_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return self._mssql_url("mssql+pyodbc")

    @property
    def sqlalchemy_async_read_database_url(self) -> str | None:
        if not self.database_read_host or self.database_url:
            return None
        return self.model_copy(update={"database_host": self.database_read_host}).sqlalchemy_async_database_url

    @property
    def sqlalchemy_async_database_url(self) -> str:
        if self.database_url:
            if self.database_url.startswith("mssql+pyodbc://"):
                return self.database_url.replace("mssql+pyodbc://", "mssql+aioodbc://", 1)
            if self.database_url.startswith("sqlite://"):
                return self.database_url.replace("sqlite://", "sqlite+aiosqlite://", 1)
            return self.database_url
        return self._mssql_url("mssql+aioodbc")


def _normalize_list_item(value: object) -> str:
    item = str(value).strip().strip("\"'")
    if item != "*" and item.startswith(("http://", "https://")):
        item = item.rstrip("/")
    return item


class Settings(
    AiSettings,
    SalesSettings,
    MarketingSettings,
    MessagingSettings,
    IntegrationsSettings,
    CatalogSettings,
    IdentitySettings,
    PlatformSettings,
):
    """Every setting of the process: platform keys + one mixin per module."""

    model_config = _settings_config()


def validate_production_secrets(settings: Settings) -> None:
    """Refuse to boot outside development with repository defaults for signing secrets."""
    if settings.is_development:
        return
    checks = (
        ("BEHAVIOR_AUDIT_SECRET", settings.behavior_audit_secret, "development-behavior-audit-secret"),
        ("IDENTITY_JWT_SECRET", settings.identity_jwt_secret or "", ""),
    )
    for env_name, value, development_default in checks:
        if not value.strip() or value == development_default:
            raise RuntimeError(
                f"{env_name} must be set to a non-default value when ENVIRONMENT={settings.environment!r}"
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
