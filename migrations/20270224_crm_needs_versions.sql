/*
  Needs analysis: several people per company page, each with their own numbered versions.

  - crm.needs_responses: one working copy per person instead of one per page. ``respondent_key`` is
    the random key their browser holds (also the ``?r=`` of their personal link).
  - crm.needs_versions: one row per send, never changed afterwards: the answers plus a copy of the
    form as it was, so a later edit of the form does not change what a version shows.

  The shared answers saved before this become one person's copy; already sent ones become version 1.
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

IF COL_LENGTH(N'crm.needs_responses', N'respondent_key') IS NULL
  ALTER TABLE crm.needs_responses ADD respondent_key CHAR(32) COLLATE Latin1_General_BIN2 NOT NULL
    CONSTRAINT DF_crm_needs_responses_key DEFAULT LOWER(CONVERT(CHAR(32), CRYPT_GEN_RANDOM(16), 2));
GO

IF EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_needs_responses_page' AND object_id = OBJECT_ID(N'crm.needs_responses'))
  DROP INDEX UX_crm_needs_responses_page ON crm.needs_responses;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_needs_responses_person' AND object_id = OBJECT_ID(N'crm.needs_responses'))
CREATE UNIQUE INDEX UX_crm_needs_responses_person ON crm.needs_responses (page_hash, respondent_key);
GO

IF OBJECT_ID(N'crm.needs_versions', N'U') IS NULL
CREATE TABLE crm.needs_versions (
  version_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_crm_needs_versions PRIMARY KEY
    CONSTRAINT DF_crm_needs_versions_id DEFAULT NEWID(),
  response_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_crm_needs_versions_response REFERENCES crm.needs_responses (response_id),
  page_hash CHAR(12) COLLATE Latin1_General_CS_AS NOT NULL,
  version_no INT NOT NULL,
  answers_json NVARCHAR(MAX) NOT NULL,
  form_json NVARCHAR(MAX) NULL,
  progress_pct INT NOT NULL CONSTRAINT DF_crm_needs_versions_progress DEFAULT 0,
  respondent_name NVARCHAR(200) NULL,
  respondent_email NVARCHAR(320) NULL,
  source_ip NVARCHAR(64) NULL,
  submitted_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_needs_versions_submitted DEFAULT SYSUTCDATETIME(),
  notified_at DATETIME2(7) NULL
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_needs_versions_no' AND object_id = OBJECT_ID(N'crm.needs_versions'))
CREATE UNIQUE INDEX UX_crm_needs_versions_no ON crm.needs_versions (response_id, version_no);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_needs_versions_page' AND object_id = OBJECT_ID(N'crm.needs_versions'))
CREATE INDEX IX_crm_needs_versions_page ON crm.needs_versions (page_hash, submitted_at);
GO

INSERT INTO crm.needs_versions (response_id, page_hash, version_no, answers_json, form_json, progress_pct,
  respondent_name, respondent_email, source_ip, submitted_at, notified_at)
SELECT r.response_id, r.page_hash, 1, r.answers_json, JSON_QUERY(p.config_json, N'$.needs.form'), r.progress_pct,
  r.respondent_name, r.respondent_email, r.source_ip, COALESCE(r.submitted_at, r.updated_at), SYSUTCDATETIME()
FROM crm.needs_responses r
JOIN crm.company_pages p ON p.page_hash = r.page_hash
WHERE r.status = N'submitted'
  AND NOT EXISTS (SELECT 1 FROM crm.needs_versions v WHERE v.response_id = r.response_id);
GO
