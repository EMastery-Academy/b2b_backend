/*
  Edited WhatsApp messages.

  crm.whatsapp_versions: every text staff saved for a journey message. Meta never lets an approved
  template change, so each version is its own template on the bot. A send uses the newest version
  Meta approved; with none, the built-in text. Approval itself is read from SendPulse, not stored.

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

IF OBJECT_ID(N'crm.whatsapp_versions', N'U') IS NULL
CREATE TABLE crm.whatsapp_versions (
  message_key NVARCHAR(60) NOT NULL,
  version INT NOT NULL,
  template_name NVARCHAR(120) NOT NULL,
  language NVARCHAR(10) NOT NULL,
  category NVARCHAR(20) NOT NULL,
  body NVARCHAR(1100) NOT NULL,
  params_json NVARCHAR(1000) NOT NULL,
  restored_from INT NULL,
  created_by NVARCHAR(320) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_whatsapp_versions_created DEFAULT SYSUTCDATETIME(),
  CONSTRAINT PK_crm_whatsapp_versions PRIMARY KEY (message_key, version),
  CONSTRAINT CK_crm_whatsapp_versions_category CHECK (category IN (N'UTILITY', N'MARKETING'))
);
GO
