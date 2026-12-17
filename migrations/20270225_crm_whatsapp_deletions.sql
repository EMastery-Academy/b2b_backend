/*
  WhatsApp templates deleted from the dashboard.

  crm.whatsapp_deletions: one row per template removed from the SendPulse bot. Sends skip these names
  at once (the workers cache the bot's list for minutes), and a deleted name is never submitted again.
  The content is kept for the record.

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

IF OBJECT_ID(N'crm.whatsapp_deletions', N'U') IS NULL
CREATE TABLE crm.whatsapp_deletions (
  template_name NVARCHAR(120) NOT NULL,
  language NVARCHAR(10) NOT NULL,
  message_key NVARCHAR(60) NOT NULL,
  provider_id NVARCHAR(64) NULL,
  components_json NVARCHAR(MAX) NULL,
  deleted_by NVARCHAR(320) NULL,
  deleted_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_whatsapp_deletions_at DEFAULT SYSUTCDATETIME(),
  CONSTRAINT PK_crm_whatsapp_deletions PRIMARY KEY (template_name, language)
);
GO
