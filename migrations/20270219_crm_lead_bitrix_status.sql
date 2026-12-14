/*
  crm.leads.bitrix_status_id: the lead's exact CRM status (e.g. UC_NOANS2), next to the semantic
  `stage` (no_answer). The admin pipeline board shows one column per CRM status from it.
  Filled by every CRM sync of the lead (application/lead_sync.py) and the hourly lead sweep.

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

IF COL_LENGTH(N'crm.leads', N'bitrix_status_id') IS NULL
  ALTER TABLE crm.leads ADD bitrix_status_id NVARCHAR(50) NULL;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_leads_bitrix_status' AND object_id = OBJECT_ID(N'crm.leads'))
  CREATE INDEX IX_crm_leads_bitrix_status ON crm.leads (bitrix_status_id, created_at DESC);
GO
