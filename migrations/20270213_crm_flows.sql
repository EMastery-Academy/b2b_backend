/*
  Custom marketing flows (operations dashboard, phase 4: visual automation builder).

  - crm.flow_definitions: one row per flow: name, status (draft | published | paused | archived),
    the editable draft graph (optimistic revision), the published version and a daily start cap.
  - crm.flow_versions: every published graph, immutable. A run (FlowRunWorkflow) gets a pinned
    copy of one version, so publishing never changes runs already in progress.

  Runs reuse crm.marketing_runs (automation = 'flow:{flow_id}') and crm.workflow_steps
  (workflow id 'crm-flow-{flow_id}-{email key}').

  New tables only; nothing existing changes. Idempotent.
*/

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;
GO

IF OBJECT_ID(N'crm.flow_definitions', N'U') IS NULL
CREATE TABLE crm.flow_definitions (
  flow_id NVARCHAR(16) NOT NULL CONSTRAINT PK_crm_flow_definitions PRIMARY KEY,
  name NVARCHAR(120) NOT NULL,
  description NVARCHAR(500) NULL,
  status NVARCHAR(12) NOT NULL CONSTRAINT DF_crm_flow_definitions_status DEFAULT N'draft',
  draft_json NVARCHAR(MAX) NOT NULL,
  draft_revision INT NOT NULL CONSTRAINT DF_crm_flow_definitions_rev DEFAULT 1,
  published_version INT NULL,
  published_at DATETIME2(7) NULL,
  published_by NVARCHAR(120) NULL,
  daily_cap INT NOT NULL CONSTRAINT DF_crm_flow_definitions_cap DEFAULT 500,
  source_builtin NVARCHAR(40) NULL,
  created_by NVARCHAR(120) NULL,
  updated_by NVARCHAR(120) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_flow_definitions_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_flow_definitions_updated DEFAULT SYSUTCDATETIME()
);
GO

IF OBJECT_ID(N'crm.flow_versions', N'U') IS NULL
CREATE TABLE crm.flow_versions (
  flow_id NVARCHAR(16) NOT NULL,
  version INT NOT NULL,
  graph_json NVARCHAR(MAX) NOT NULL,
  published_by NVARCHAR(120) NULL,
  published_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_flow_versions_published DEFAULT SYSUTCDATETIME(),
  note NVARCHAR(300) NULL,
  CONSTRAINT PK_crm_flow_versions PRIMARY KEY (flow_id, version)
);
GO
