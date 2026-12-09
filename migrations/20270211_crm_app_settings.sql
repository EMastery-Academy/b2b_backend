/*
  Admin-managed runtime settings (operations dashboard -> Settings), non-secret values only.
  Port of B2C's b2c.app_settings without the secret columns: this backend has no secrets
  store, so secrets stay in the environment and are never written here.
  Read by app/core/settings_runtime.py (stored value > env > default), written by
  PUT/DELETE /api/v1/admin/settings/integrations (app/platform/settings_router.py). Idempotent.

    .venv/bin/python scripts/apply_sql_migration.py migrations/20270211_crm_app_settings.sql
*/

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;
GO

IF SCHEMA_ID(N'crm') IS NULL
    EXEC(N'CREATE SCHEMA crm');
GO

IF OBJECT_ID(N'crm.app_settings', N'U') IS NULL
CREATE TABLE crm.app_settings (
    setting_key NVARCHAR(128) NOT NULL CONSTRAINT PK_crm_app_settings PRIMARY KEY,
    -- JSON text of the value (no ISJSON check: it rejects scalars before SQL Server 2022).
    value_json NVARCHAR(MAX) NULL,
    updated_by UNIQUEIDENTIFIER NULL,
    updated_by_email NVARCHAR(320) NULL,
    updated_at DATETIME2 NOT NULL CONSTRAINT DF_crm_app_settings_updated_at DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_app_settings_updated_at'
               AND object_id = OBJECT_ID(N'crm.app_settings'))
    CREATE INDEX IX_crm_app_settings_updated_at ON crm.app_settings(updated_at DESC);
GO
