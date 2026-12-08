/*
  Landing-page form submissions (Framer forms posting to POST /api/v1/crm/forms/{form_key}),
  e.g. "صفحة التسويق المتكامل" (integrated-marketing). Stored raw, then the sales team is
  emailed; failed notifications are retried by the CRM worker.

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

IF OBJECT_ID(N'crm.form_submissions', N'U') IS NULL
CREATE TABLE crm.form_submissions (
  submission_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_crm_form_submissions PRIMARY KEY
    CONSTRAINT DF_crm_form_submissions_id DEFAULT NEWID(),
  form_key NVARCHAR(60) NOT NULL,
  external_id NVARCHAR(120) NULL,             -- Framer-Webhook-Submission-Id (dedupe of retries)
  payload_json NVARCHAR(MAX) NOT NULL,
  full_name NVARCHAR(200) NULL,
  email NVARCHAR(320) NULL,
  phone NVARCHAR(64) NULL,
  company NVARCHAR(200) NULL,
  source_ip NVARCHAR(64) NULL,
  user_agent NVARCHAR(400) NULL,
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_form_submissions_status DEFAULT N'received', -- received | notified | failed
  notify_attempts INT NOT NULL CONSTRAINT DF_crm_form_submissions_attempts DEFAULT 0,
  notified_to NVARCHAR(400) NULL,
  notified_at DATETIME2(7) NULL,
  forwarded_at DATETIME2(7) NULL,
  last_error NVARCHAR(1000) NULL,
  bitrix_lead_id BIGINT NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_form_submissions_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_form_submissions_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_form_submissions_external' AND object_id = OBJECT_ID(N'crm.form_submissions'))
CREATE UNIQUE INDEX UX_crm_form_submissions_external ON crm.form_submissions(form_key, external_id) WHERE external_id IS NOT NULL;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_form_submissions_pending' AND object_id = OBJECT_ID(N'crm.form_submissions'))
CREATE INDEX IX_crm_form_submissions_pending ON crm.form_submissions(status, created_at) INCLUDE (form_key, notify_attempts);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_form_submissions_form' AND object_id = OBJECT_ID(N'crm.form_submissions'))
CREATE INDEX IX_crm_form_submissions_form ON crm.form_submissions(form_key, created_at DESC);
GO

-- Bitrix lead creation for form submissions (with failover to the app proxy) and the channel.
IF COL_LENGTH(N'crm.form_submissions', N'channel') IS NULL
  ALTER TABLE crm.form_submissions ADD channel NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_form_submissions_channel DEFAULT N'framer';
GO
IF COL_LENGTH(N'crm.form_submissions', N'bitrix_attempts') IS NULL
  ALTER TABLE crm.form_submissions ADD bitrix_attempts INT NOT NULL CONSTRAINT DF_crm_form_submissions_bx_attempts DEFAULT 0;
GO
IF COL_LENGTH(N'crm.form_submissions', N'bitrix_error') IS NULL
  ALTER TABLE crm.form_submissions ADD bitrix_error NVARCHAR(500) NULL;
GO
IF COL_LENGTH(N'crm.form_submissions', N'bitrix_synced_at') IS NULL
  ALTER TABLE crm.form_submissions ADD bitrix_synced_at DATETIME2(7) NULL;
GO
