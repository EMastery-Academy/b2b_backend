/*
  crm.leads.status gains 'deleted': the lead was deleted in the CRM (application/lead_sync.py).
  A deleted lead keeps its row (history, tags, step log) but its journey is never restarted, and
  its sequences and nurture series stop at their next check.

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

IF EXISTS (
  SELECT 1 FROM sys.check_constraints
  WHERE name = N'CK_crm_leads_status' AND parent_object_id = OBJECT_ID(N'crm.leads')
    AND definition NOT LIKE N'%deleted%'
)
ALTER TABLE crm.leads DROP CONSTRAINT CK_crm_leads_status;
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.check_constraints
  WHERE name = N'CK_crm_leads_status' AND parent_object_id = OBJECT_ID(N'crm.leads')
)
ALTER TABLE crm.leads ADD CONSTRAINT CK_crm_leads_status
  CHECK (status IN (N'pending_start', N'running', N'completed', N'failed', N'deleted'));
GO
