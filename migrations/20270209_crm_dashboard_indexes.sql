/*
  Indexes behind the B2B operations dashboard's read endpoints (app/modules/{sales,marketing}/presentation/
  dashboard_router.py): date-range stats on leads and steps, the step
  feed, deal lists and the webhook feed. Read-only paths; no data changes. Idempotent.
*/

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_leads_created' AND object_id = OBJECT_ID(N'crm.leads'))
    CREATE INDEX IX_crm_leads_created ON crm.leads(created_at)
        INCLUDE (source, status, stage, country_code, utm_source, assigned_user_id);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_leads_deal' AND object_id = OBJECT_ID(N'crm.leads'))
    CREATE INDEX IX_crm_leads_deal ON crm.leads(bitrix_deal_id, created_at) WHERE bitrix_deal_id IS NOT NULL;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_workflow_steps_created' AND object_id = OBJECT_ID(N'crm.workflow_steps'))
    CREATE INDEX IX_crm_workflow_steps_created ON crm.workflow_steps(created_at)
        INCLUDE (workflow_id, action, status);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_workflow_executions_kind_updated' AND object_id = OBJECT_ID(N'crm.workflow_executions'))
    CREATE INDEX IX_crm_workflow_executions_kind_updated ON crm.workflow_executions(kind, status, updated_at);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_lead_tags_lead' AND object_id = OBJECT_ID(N'crm.lead_tags'))
    CREATE INDEX IX_crm_lead_tags_lead ON crm.lead_tags(lead_id, tag) WHERE lead_id IS NOT NULL;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_inbound_events_received' AND object_id = OBJECT_ID(N'crm.inbound_events'))
    CREATE INDEX IX_crm_inbound_events_received ON crm.inbound_events(received_at) INCLUDE (source, status);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_marketing_signals_day' AND object_id = OBJECT_ID(N'crm.marketing_signals'))
    CREATE INDEX IX_crm_marketing_signals_day ON crm.marketing_signals(ksa_day) INCLUDE (signal, points);
GO
