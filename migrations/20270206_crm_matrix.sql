/*
  CRM automation matrix: SA-* tags and the Bitrix simulator.

  - crm.lead_tags: SA-Registered / SA-Booked / SA-Attended / SA-NoShow / SA-Nurture / SA-Quote /
    SA-Won per lead (or per deal when no lead is linked). Also the "once per customer" guard
    for milestones both journeys can see (attended, won).
  - crm.sim_records: Bitrix records while CRM_BITRIX_MODE=simulate (ids >= 9000000), stored as
    the raw REST field dict so the simulator returns exactly what crm.lead.get / crm.deal.get do.
  - crm.sim_calls: every simulated REST call (method, params, result) for inspection.

  Lives in the `crm` schema with no references to `b2c`/`legacy`. Idempotent.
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

IF OBJECT_ID(N'crm.lead_tags', N'U') IS NULL
CREATE TABLE crm.lead_tags (
  subject_key NVARCHAR(80) NOT NULL,          -- "lead:<uuid>" or "deal:<bitrix id>"
  tag NVARCHAR(40) NOT NULL,
  lead_id UNIQUEIDENTIFIER NULL,
  bitrix_lead_id BIGINT NULL,
  bitrix_deal_id BIGINT NULL,
  email NVARCHAR(320) NULL,
  phone NVARCHAR(32) NULL,
  matrix_row INT NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_lead_tags_created DEFAULT SYSUTCDATETIME(),
  CONSTRAINT PK_crm_lead_tags PRIMARY KEY (subject_key, tag)
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_lead_tags_tag' AND object_id = OBJECT_ID(N'crm.lead_tags'))
CREATE INDEX IX_crm_lead_tags_tag ON crm.lead_tags(tag, created_at) INCLUDE (lead_id, email, phone);
GO

IF OBJECT_ID(N'crm.sim_records', N'U') IS NULL
CREATE TABLE crm.sim_records (
  entity NVARCHAR(16) NOT NULL,               -- lead | deal | contact | activity | task | comment
  id BIGINT NOT NULL,
  fields_json NVARCHAR(MAX) NOT NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_sim_records_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_sim_records_updated DEFAULT SYSUTCDATETIME(),
  CONSTRAINT PK_crm_sim_records PRIMARY KEY (entity, id)
);
GO

IF OBJECT_ID(N'crm.sim_calls', N'U') IS NULL
CREATE TABLE crm.sim_calls (
  call_id BIGINT IDENTITY(1, 1) NOT NULL CONSTRAINT PK_crm_sim_calls PRIMARY KEY,
  method NVARCHAR(80) NOT NULL,
  params_json NVARCHAR(MAX) NULL,
  result_json NVARCHAR(MAX) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_sim_calls_created DEFAULT SYSUTCDATETIME()
);
GO
