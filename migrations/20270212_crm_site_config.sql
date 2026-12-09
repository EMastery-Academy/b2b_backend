/*
  B2B landing runtime config (operations dashboard, phase 3): tracking pixel IDs and home section
  order/visibility, read by the landing from GET /api/v1/b2b/site-config.

  - crm.site_config: one JSON document per config key ('b2b_landing'), optimistic revision.
    No row = the landing keeps its build-time defaults.

  New table only; nothing existing changes. Idempotent.
*/

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;
GO

IF OBJECT_ID(N'crm.site_config', N'U') IS NULL
CREATE TABLE crm.site_config (
  config_key NVARCHAR(40) NOT NULL CONSTRAINT PK_crm_site_config PRIMARY KEY,
  value_json NVARCHAR(MAX) NOT NULL,
  revision INT NOT NULL CONSTRAINT DF_crm_site_config_rev DEFAULT 1,
  updated_by NVARCHAR(120) NULL,
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_site_config_updated DEFAULT SYSUTCDATETIME(),
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_site_config_created DEFAULT SYSUTCDATETIME()
);
GO
