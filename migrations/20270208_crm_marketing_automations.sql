/*
  CRM marketing automations (A02–A09, known visitor, intent scoring) run by the backend instead of
  ActiveCampaign's automation builder. See app/modules/crm/domain/marketing_automations.py.

  - crm.marketing_contacts: one row per email (key = sha256 of the lower-cased email). The tags the
    backend sent to ActiveCampaign for this person (the segment, stage:*, evt:* ...), so automations
    branch and stop on the same tags AC shows, plus the "one marketing email a day" clock.
  - crm.marketing_signals: first-party intent signals (page visits, clicks, demo request) with their
    points; the B2B intent score is the sum of the last 30 days. One row per signal per KSA day.
  - crm.marketing_runs: projection of each MarketingAutomationWorkflow (admin + reporting).
  - crm.marketing_templates: email copy written by the marketing team. An automation email is sent
    only once its template row exists with ready = 1.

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

IF OBJECT_ID(N'crm.marketing_contacts', N'U') IS NULL
CREATE TABLE crm.marketing_contacts (
  email_key CHAR(64) NOT NULL CONSTRAINT PK_crm_marketing_contacts PRIMARY KEY,
  email NVARCHAR(320) NOT NULL,
  full_name NVARCHAR(200) NULL,
  company NVARCHAR(200) NULL,
  lead_id UNIQUEIDENTIFIER NULL,
  tags_json NVARCHAR(MAX) NOT NULL CONSTRAINT DF_crm_marketing_contacts_tags DEFAULT N'[]',
  fields_json NVARCHAR(MAX) NULL,
  last_marketing_email_at DATETIME2(7) NULL,
  intent_alerted_at DATETIME2(7) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_marketing_contacts_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_marketing_contacts_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_marketing_contacts_lead' AND object_id = OBJECT_ID(N'crm.marketing_contacts'))
CREATE INDEX IX_crm_marketing_contacts_lead ON crm.marketing_contacts(lead_id) WHERE lead_id IS NOT NULL;
GO

IF OBJECT_ID(N'crm.marketing_signals', N'U') IS NULL
CREATE TABLE crm.marketing_signals (
  signal_id BIGINT IDENTITY(1, 1) NOT NULL CONSTRAINT PK_crm_marketing_signals PRIMARY KEY,
  email_key CHAR(64) NOT NULL,
  signal NVARCHAR(60) NOT NULL,
  points INT NOT NULL,
  ksa_day DATE NOT NULL,
  detail NVARCHAR(300) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_marketing_signals_created DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_marketing_signals_day' AND object_id = OBJECT_ID(N'crm.marketing_signals'))
CREATE UNIQUE INDEX UX_crm_marketing_signals_day ON crm.marketing_signals(email_key, signal, ksa_day);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_marketing_signals_recent' AND object_id = OBJECT_ID(N'crm.marketing_signals'))
CREATE INDEX IX_crm_marketing_signals_recent ON crm.marketing_signals(email_key, created_at) INCLUDE (points);
GO

IF OBJECT_ID(N'crm.marketing_runs', N'U') IS NULL
CREATE TABLE crm.marketing_runs (
  workflow_id NVARCHAR(200) NOT NULL CONSTRAINT PK_crm_marketing_runs PRIMARY KEY,
  automation NVARCHAR(40) NOT NULL,
  email_key CHAR(64) NOT NULL,
  lead_id UNIQUEIDENTIFIER NULL,
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_marketing_runs_status DEFAULT N'running',
  current_step NVARCHAR(80) NULL,
  detail NVARCHAR(300) NULL,
  started_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_marketing_runs_started DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_marketing_runs_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_marketing_runs_contact' AND object_id = OBJECT_ID(N'crm.marketing_runs'))
CREATE INDEX IX_crm_marketing_runs_contact ON crm.marketing_runs(email_key, started_at);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_marketing_runs_automation' AND object_id = OBJECT_ID(N'crm.marketing_runs'))
CREATE INDEX IX_crm_marketing_runs_automation ON crm.marketing_runs(automation, status, updated_at);
GO

IF OBJECT_ID(N'crm.marketing_templates', N'U') IS NULL
CREATE TABLE crm.marketing_templates (
  template_key NVARCHAR(80) NOT NULL CONSTRAINT PK_crm_marketing_templates PRIMARY KEY,
  subject NVARCHAR(200) NOT NULL,
  heading NVARCHAR(200) NULL,
  lines_json NVARCHAR(MAX) NOT NULL,          -- JSON array of paragraphs; {name} {company} {invited_by} {meeting_at}
  button_label NVARCHAR(80) NULL,
  button_url NVARCHAR(500) NULL,              -- empty = the booking link
  ready BIT NOT NULL CONSTRAINT DF_crm_marketing_templates_ready DEFAULT 0,
  updated_by NVARCHAR(120) NULL,
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_marketing_templates_updated DEFAULT SYSUTCDATETIME()
);
GO
