/*
  CRM workflow foundation (B2B Sales Academy -> Bitrix24).

  Everything lives in its own `crm` schema and never references `b2c` or `legacy`
  (no foreign keys, no cross-schema views), so the schema can later move to a
  separate events/workflow database by pointing CRM_DATABASE_URL at it.

  - crm.leads:               one row per captured lead (form intake or adopted from Bitrix).
  - crm.inbound_events:      Bitrix24 outbound-webhook inbox, deduplicated by dedupe_key.
  - crm.workflow_executions: projection of each Temporal lead/deal journey (admin + reporting).
  - crm.workflow_steps:      one row per side effect (email, WhatsApp, task, stage move);
                             UNIQUE(workflow_id, step_key) stops a retried activity double-sending.
  - crm.stage_map:           Bitrix status/stage id -> semantic stage (NEW, MEETING, WON, ...).
  - crm.sync_cursor:         reconciler watermark per entity type.
*/

IF SCHEMA_ID(N'crm') IS NULL
    EXEC(N'CREATE SCHEMA crm');
GO

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;

IF OBJECT_ID(N'crm.leads', N'U') IS NULL
CREATE TABLE crm.leads (
  lead_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT DF_crm_leads_id DEFAULT NEWID()
    CONSTRAINT PK_crm_leads PRIMARY KEY,
  idempotency_key NVARCHAR(100) NULL,
  source NVARCHAR(40) NOT NULL
    CONSTRAINT CK_crm_leads_source
    CHECK (source IN (N'booking_form', N'direct_form', N'fallback', N'bitrix')),
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_leads_status DEFAULT N'pending_start'
    CONSTRAINT CK_crm_leads_status
    CHECK (status IN (N'pending_start', N'running', N'completed', N'failed')),
  company NVARCHAR(200) NULL,
  full_name NVARCHAR(150) NULL,
  email NVARCHAR(254) NULL,
  phone NVARCHAR(32) NULL,
  employees_band NVARCHAR(20) NULL,
  sales_employees INT NULL,
  country_code NCHAR(2) NULL,
  country_name NVARCHAR(120) NULL,
  website NVARCHAR(300) NULL,
  utm_source NVARCHAR(200) NULL,
  utm_medium NVARCHAR(200) NULL,
  utm_campaign NVARCHAR(200) NULL,
  utm_content NVARCHAR(200) NULL,
  utm_term NVARCHAR(200) NULL,
  gclid NVARCHAR(300) NULL,
  fbclid NVARCHAR(300) NULL,
  referrer NVARCHAR(1000) NULL,
  landing_path NVARCHAR(500) NULL,
  payload_json NVARCHAR(MAX) NULL
    CONSTRAINT CK_crm_leads_payload_json CHECK (payload_json IS NULL OR ISJSON(payload_json) = 1),
  bitrix_lead_id BIGINT NULL,
  bitrix_deal_id BIGINT NULL,
  assigned_user_id BIGINT NULL,
  stage NVARCHAR(40) NULL,
  workflow_id NVARCHAR(200) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_leads_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_leads_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'UX_crm_leads_idempotency' AND object_id = OBJECT_ID(N'crm.leads')
)
CREATE UNIQUE INDEX UX_crm_leads_idempotency ON crm.leads(idempotency_key)
WHERE idempotency_key IS NOT NULL;
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'UX_crm_leads_bitrix_lead' AND object_id = OBJECT_ID(N'crm.leads')
)
CREATE UNIQUE INDEX UX_crm_leads_bitrix_lead ON crm.leads(bitrix_lead_id)
WHERE bitrix_lead_id IS NOT NULL;
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'IX_crm_leads_status_created' AND object_id = OBJECT_ID(N'crm.leads')
)
CREATE INDEX IX_crm_leads_status_created ON crm.leads(status, created_at);
GO

IF OBJECT_ID(N'crm.inbound_events', N'U') IS NULL
CREATE TABLE crm.inbound_events (
  event_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT DF_crm_inbound_events_id DEFAULT NEWID()
    CONSTRAINT PK_crm_inbound_events PRIMARY KEY,
  source NVARCHAR(40) NOT NULL,
  event_type NVARCHAR(80) NOT NULL,
  entity_type NVARCHAR(20) NOT NULL,
  entity_id BIGINT NOT NULL,
  dedupe_key NVARCHAR(128) NOT NULL,
  payload_json NVARCHAR(MAX) NULL
    CONSTRAINT CK_crm_inbound_events_payload CHECK (payload_json IS NULL OR ISJSON(payload_json) = 1),
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_inbound_events_status DEFAULT N'received'
    CONSTRAINT CK_crm_inbound_events_status
    CHECK (status IN (N'received', N'signalled', N'ignored', N'failed')),
  attempts INT NOT NULL CONSTRAINT DF_crm_inbound_events_attempts DEFAULT 0,
  error NVARCHAR(1000) NULL,
  received_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_inbound_events_received DEFAULT SYSUTCDATETIME(),
  processed_at DATETIME2(7) NULL,
  CONSTRAINT UQ_crm_inbound_events_dedupe UNIQUE (dedupe_key)
);
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'IX_crm_inbound_events_status' AND object_id = OBJECT_ID(N'crm.inbound_events')
)
CREATE INDEX IX_crm_inbound_events_status ON crm.inbound_events(status, received_at);
GO

IF OBJECT_ID(N'crm.workflow_executions', N'U') IS NULL
CREATE TABLE crm.workflow_executions (
  workflow_id NVARCHAR(200) NOT NULL CONSTRAINT PK_crm_workflow_executions PRIMARY KEY,
  kind NVARCHAR(10) NOT NULL CONSTRAINT CK_crm_workflow_executions_kind CHECK (kind IN (N'lead', N'deal')),
  lead_id UNIQUEIDENTIFIER NULL,
  bitrix_entity_id BIGINT NULL,
  current_step NVARCHAR(80) NULL,
  stage NVARCHAR(40) NULL,
  bitrix_stage_id NVARCHAR(80) NULL,
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_workflow_executions_status DEFAULT N'running'
    CONSTRAINT CK_crm_workflow_executions_status
    CHECK (status IN (N'running', N'waiting', N'completed', N'failed')),
  next_run_at DATETIME2(7) NULL,
  started_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_workflow_executions_started DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_workflow_executions_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'IX_crm_workflow_executions_entity' AND object_id = OBJECT_ID(N'crm.workflow_executions')
)
CREATE INDEX IX_crm_workflow_executions_entity ON crm.workflow_executions(kind, bitrix_entity_id);
GO

IF OBJECT_ID(N'crm.workflow_steps', N'U') IS NULL
CREATE TABLE crm.workflow_steps (
  step_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT DF_crm_workflow_steps_id DEFAULT NEWID()
    CONSTRAINT PK_crm_workflow_steps PRIMARY KEY,
  workflow_id NVARCHAR(200) NOT NULL,
  step_key NVARCHAR(160) NOT NULL,
  action NVARCHAR(40) NOT NULL,
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_workflow_steps_status DEFAULT N'pending'
    CONSTRAINT CK_crm_workflow_steps_status
    CHECK (status IN (N'pending', N'succeeded', N'skipped', N'failed')),
  attempts INT NOT NULL CONSTRAINT DF_crm_workflow_steps_attempts DEFAULT 0,
  provider_reference NVARCHAR(200) NULL,
  detail NVARCHAR(1000) NULL,
  error NVARCHAR(1000) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_workflow_steps_created DEFAULT SYSUTCDATETIME(),
  executed_at DATETIME2(7) NULL,
  CONSTRAINT UQ_crm_workflow_steps_key UNIQUE (workflow_id, step_key)
);
GO

IF OBJECT_ID(N'crm.stage_map', N'U') IS NULL
CREATE TABLE crm.stage_map (
  entity_type NVARCHAR(10) NOT NULL CONSTRAINT CK_crm_stage_map_entity CHECK (entity_type IN (N'lead', N'deal')),
  bitrix_stage_id NVARCHAR(80) NOT NULL,
  category_id INT NOT NULL CONSTRAINT DF_crm_stage_map_category DEFAULT 0,
  name NVARCHAR(200) NULL,
  semantics NVARCHAR(4) NULL,
  semantic_key NVARCHAR(40) NULL,
  sort_order INT NOT NULL CONSTRAINT DF_crm_stage_map_sort DEFAULT 0,
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_stage_map_updated DEFAULT SYSUTCDATETIME(),
  CONSTRAINT PK_crm_stage_map PRIMARY KEY (entity_type, bitrix_stage_id)
);
GO

IF OBJECT_ID(N'crm.sync_cursor', N'U') IS NULL
CREATE TABLE crm.sync_cursor (
  entity_type NVARCHAR(10) NOT NULL CONSTRAINT PK_crm_sync_cursor PRIMARY KEY,
  last_modified_at DATETIME2(7) NULL,
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_sync_cursor_updated DEFAULT SYSUTCDATETIME()
);
GO
