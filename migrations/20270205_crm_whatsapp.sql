/*
  CRM WhatsApp via the SendPulse API: contacts the journeys messaged, for reply polling.

  - crm.whatsapp_contacts: one row per phone we sent a template to. The poller reads recent
    messages only for rows still inside watch_until, so no SendPulse webhook is needed (the
    bot's single webhook belongs to another integration and must not change).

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

IF OBJECT_ID(N'crm.whatsapp_contacts', N'U') IS NULL
CREATE TABLE crm.whatsapp_contacts (
  phone NVARCHAR(32) NOT NULL CONSTRAINT PK_crm_whatsapp_contacts PRIMARY KEY,
  sendpulse_contact_id NVARCHAR(64) NULL,
  lead_id UNIQUEIDENTIFIER NULL,
  bitrix_lead_id BIGINT NULL,
  bitrix_deal_id BIGINT NULL,
  last_template NVARCHAR(120) NULL,
  last_outbound_at DATETIME2(7) NULL,
  last_inbound_seen_at DATETIME2(7) NULL,
  last_reply_text NVARCHAR(500) NULL,
  replies INT NOT NULL CONSTRAINT DF_crm_whatsapp_contacts_replies DEFAULT 0,
  watch_until DATETIME2(7) NULL,
  last_polled_at DATETIME2(7) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_whatsapp_contacts_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_whatsapp_contacts_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_whatsapp_contacts_watch' AND object_id = OBJECT_ID(N'crm.whatsapp_contacts'))
CREATE INDEX IX_crm_whatsapp_contacts_watch ON crm.whatsapp_contacts(watch_until, last_polled_at)
  INCLUDE (sendpulse_contact_id, lead_id, bitrix_lead_id, bitrix_deal_id, last_inbound_seen_at);
GO
