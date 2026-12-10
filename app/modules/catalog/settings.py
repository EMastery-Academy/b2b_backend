"""B2B library / showcase settings."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings


class CatalogSettings(BaseSettings):
    # Read-only connection to the database holding the LMS mirror (`legacy` schema) that the
    # B2B library reads (courses, tracks, trainers). Empty = the app database (dev mirror).
    legacy_database_url: str | None = Field(default=None, validation_alias="LEGACY_DATABASE_URL")
    legacy_schema: str = "legacy"
    # Local copy of the library's source tables (infrastructure/source_sync.py). On: the worker's
    # `catalog` module copies them from CATALOG_SOURCE_URL (empty = LEGACY_DATABASE_URL) into this
    # database every CATALOG_SYNC_INTERVAL_SECONDS, and requests read the copy once it is complete,
    # so no request waits on B2C's database. Off: requests read the source directly.
    catalog_sync_enabled: bool = True
    catalog_source_url: str | None = Field(default=None, validation_alias="CATALOG_SOURCE_URL")
    catalog_sync_interval_seconds: int = Field(default=3600, ge=60)
    # Currency of legacy prices (MAS_DEF_Consultancy has no currency column).
    legacy_order_currency: str = Field(default="SAR", min_length=3, max_length=3)
