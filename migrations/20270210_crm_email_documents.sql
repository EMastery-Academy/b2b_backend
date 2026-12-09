/*
  Email studio (B2B operations dashboard, phase 2): editable documents for every customer email.

  - crm.email_documents: one row per email key (journey keys from messaging/infrastructure/b2b_emails.py MESSAGES,
    marketing keys mkt_*). draft_json is what the studio edits (optimistic revision); published_json
    is what sends use. A key with no published document keeps its code builder / marketing copy.
  - crm.email_document_versions: every publish, for history and restore.

  New tables only; nothing existing changes. Idempotent.
*/

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;
GO

IF OBJECT_ID(N'crm.email_documents', N'U') IS NULL
CREATE TABLE crm.email_documents (
  template_key NVARCHAR(80) NOT NULL CONSTRAINT PK_crm_email_documents PRIMARY KEY,
  kind NVARCHAR(20) NOT NULL,                       -- journey | nurture | marketing
  draft_json NVARCHAR(MAX) NOT NULL,
  draft_revision INT NOT NULL CONSTRAINT DF_crm_email_documents_rev DEFAULT 1,
  published_json NVARCHAR(MAX) NULL,
  published_version INT NULL,
  published_at DATETIME2(7) NULL,
  published_by NVARCHAR(120) NULL,
  updated_by NVARCHAR(120) NULL,
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_email_documents_updated DEFAULT SYSUTCDATETIME(),
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_email_documents_created DEFAULT SYSUTCDATETIME()
);
GO

IF OBJECT_ID(N'crm.email_document_versions', N'U') IS NULL
CREATE TABLE crm.email_document_versions (
  template_key NVARCHAR(80) NOT NULL,
  version INT NOT NULL,
  doc_json NVARCHAR(MAX) NOT NULL,
  published_by NVARCHAR(120) NULL,
  published_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_email_document_versions_at DEFAULT SYSUTCDATETIME(),
  note NVARCHAR(300) NULL,
  CONSTRAINT PK_crm_email_document_versions PRIMARY KEY (template_key, version)
);
GO
