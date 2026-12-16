/*
  Sales journeys edited in the visual builder (sales/domain/journey_flows.py).

  crm.journey_flows: one row per journey staff touched: on/off, the draft, the live version. No row
  (or published_version NULL) = the built-in graph runs.
  crm.journey_flow_versions: every published graph, immutable. A run gets a pinned copy at start, so
  publishing changes only customers who enter the journey afterwards.
  crm.journey_runs: one row per customer run, for the dashboard (Temporal holds the truth).

  Idempotent.
*/

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;
GO

IF OBJECT_ID(N'crm.journey_flows', N'U') IS NULL
CREATE TABLE crm.journey_flows (
  journey_key NVARCHAR(40) NOT NULL CONSTRAINT PK_crm_journey_flows PRIMARY KEY,
  enabled BIT NOT NULL CONSTRAINT DF_crm_journey_flows_enabled DEFAULT 1,
  draft_json NVARCHAR(MAX) NULL,
  draft_revision INT NOT NULL CONSTRAINT DF_crm_journey_flows_rev DEFAULT 0,
  published_version INT NULL,
  published_at DATETIME2(7) NULL,
  published_by NVARCHAR(320) NULL,
  updated_by NVARCHAR(320) NULL,
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_journey_flows_updated DEFAULT SYSUTCDATETIME()
);
GO

IF OBJECT_ID(N'crm.journey_flow_versions', N'U') IS NULL
CREATE TABLE crm.journey_flow_versions (
  journey_key NVARCHAR(40) NOT NULL,
  version INT NOT NULL,
  graph_json NVARCHAR(MAX) NOT NULL,
  note NVARCHAR(300) NULL,
  published_by NVARCHAR(320) NULL,
  published_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_journey_flow_versions_at DEFAULT SYSUTCDATETIME(),
  CONSTRAINT PK_crm_journey_flow_versions PRIMARY KEY (journey_key, version)
);
GO

IF OBJECT_ID(N'crm.journey_runs', N'U') IS NULL
CREATE TABLE crm.journey_runs (
  workflow_id NVARCHAR(200) NOT NULL CONSTRAINT PK_crm_journey_runs PRIMARY KEY,
  journey_key NVARCHAR(40) NOT NULL,
  version INT NOT NULL,
  lead_id NVARCHAR(36) NULL,
  bitrix_deal_id INT NULL,
  status NVARCHAR(12) NOT NULL CONSTRAINT DF_crm_journey_runs_status DEFAULT N'running',
  current_node NVARCHAR(40) NULL,
  next_run_at DATETIME2(7) NULL,
  detail NVARCHAR(200) NULL,
  started_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_journey_runs_started DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_journey_runs_updated DEFAULT SYSUTCDATETIME(),
  CONSTRAINT CK_crm_journey_runs_status CHECK (status IN (N'running', N'completed', N'stopped'))
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_journey_runs_lead' AND object_id = OBJECT_ID(N'crm.journey_runs'))
  CREATE INDEX IX_crm_journey_runs_lead ON crm.journey_runs (lead_id) INCLUDE (journey_key, status);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_journey_runs_key' AND object_id = OBJECT_ID(N'crm.journey_runs'))
  CREATE INDEX IX_crm_journey_runs_key ON crm.journey_runs (journey_key, status, updated_at DESC);
GO
