"""B2B library / showcase settings."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings


class CatalogSettings(BaseSettings):
    # Read-only connection to the database holding the LMS mirror (`legacy` schema) that the
    # B2B library reads (courses, tracks, trainers). Empty = the app database (dev mirror).
    legacy_database_url: str | None = Field(default=None, validation_alias="LEGACY_DATABASE_URL")
    legacy_schema: str = "legacy"
    # Currency of legacy prices (MAS_DEF_Consultancy has no currency column).
    legacy_order_currency: str = Field(default="SAR", min_length=3, max_length=3)
