/*
  Assessments (public quizzes on the Sales Academy site, edited in the B2B dashboard).

  - crm.assessments: one row per assessment: the working draft, status and team settings.
  - crm.assessment_versions: a copy of the document per publish, never changed afterwards, so a
    later edit does not change old results.
  - crm.assessment_responses: one row per person who started (contact and result once finished).
  - crm.assessment_answers: one row per answered question (the analytics group by it).
  Idempotent.
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

IF OBJECT_ID(N'crm.assessments', N'U') IS NULL
CREATE TABLE crm.assessments (
  assessment_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_crm_assessments PRIMARY KEY
    CONSTRAINT DF_crm_assessments_id DEFAULT NEWID(),
  slug NVARCHAR(60) NOT NULL,
  title NVARCHAR(200) NOT NULL,
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_assessments_status DEFAULT N'draft', -- draft | published | archived
  draft_json NVARCHAR(MAX) NOT NULL,
  settings_json NVARCHAR(MAX) NOT NULL CONSTRAINT DF_crm_assessments_settings DEFAULT N'{}',
  revision INT NOT NULL CONSTRAINT DF_crm_assessments_revision DEFAULT 1,
  live_version_id UNIQUEIDENTIFIER NULL,
  updated_by NVARCHAR(100) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_assessments_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_assessments_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_assessments_slug' AND object_id = OBJECT_ID(N'crm.assessments'))
CREATE UNIQUE INDEX UX_crm_assessments_slug ON crm.assessments (slug);
GO

IF OBJECT_ID(N'crm.assessment_versions', N'U') IS NULL
CREATE TABLE crm.assessment_versions (
  version_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_crm_assessment_versions PRIMARY KEY
    CONSTRAINT DF_crm_assessment_versions_id DEFAULT NEWID(),
  assessment_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_crm_assessment_versions_assessment REFERENCES crm.assessments (assessment_id),
  version_no INT NOT NULL,
  doc_json NVARCHAR(MAX) NOT NULL,
  published_by NVARCHAR(100) NULL,
  published_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_assessment_versions_at DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_assessment_versions_no' AND object_id = OBJECT_ID(N'crm.assessment_versions'))
CREATE UNIQUE INDEX UX_crm_assessment_versions_no ON crm.assessment_versions (assessment_id, version_no);
GO

IF OBJECT_ID(N'crm.assessment_responses', N'U') IS NULL
CREATE TABLE crm.assessment_responses (
  response_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_crm_assessment_responses PRIMARY KEY
    CONSTRAINT DF_crm_assessment_responses_id DEFAULT NEWID(),
  assessment_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_crm_assessment_responses_assessment REFERENCES crm.assessments (assessment_id),
  version_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_crm_assessment_responses_version REFERENCES crm.assessment_versions (version_id),
  respondent_key CHAR(32) COLLATE Latin1_General_BIN2 NOT NULL, -- random, made by the browser per attempt
  result_token CHAR(32) COLLATE Latin1_General_BIN2 NOT NULL,   -- the private result link
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_assessment_responses_status DEFAULT N'started', -- started | completed
  answered INT NOT NULL CONSTRAINT DF_crm_assessment_responses_answered DEFAULT 0,
  full_name NVARCHAR(200) NULL,
  company NVARCHAR(200) NULL,
  job_title NVARCHAR(200) NULL,
  team_size NVARCHAR(40) NULL,                                   -- the option id
  phone NVARCHAR(64) NULL,
  email NVARCHAR(320) NULL,
  score INT NULL,
  level_id NVARCHAR(40) NULL,
  result_json NVARCHAR(MAX) NULL,
  utm_source NVARCHAR(200) NULL,
  utm_medium NVARCHAR(200) NULL,
  utm_campaign NVARCHAR(200) NULL,
  attribution_json NVARCHAR(MAX) NULL,
  source_ip NVARCHAR(64) NULL,
  submission_id UNIQUEIDENTIFIER NULL,                           -- crm.form_submissions: team email + Bitrix lead
  email_status NVARCHAR(20) NULL,                                -- result email: pending | sending | sent | failed | skipped
  email_attempts INT NOT NULL CONSTRAINT DF_crm_assessment_responses_attempts DEFAULT 0,
  started_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_assessment_responses_started DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_assessment_responses_updated DEFAULT SYSUTCDATETIME(),
  completed_at DATETIME2(7) NULL
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_assessment_responses_person' AND object_id = OBJECT_ID(N'crm.assessment_responses'))
CREATE UNIQUE INDEX UX_crm_assessment_responses_person ON crm.assessment_responses (assessment_id, respondent_key);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_assessment_responses_token' AND object_id = OBJECT_ID(N'crm.assessment_responses'))
CREATE UNIQUE INDEX UX_crm_assessment_responses_token ON crm.assessment_responses (result_token);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_assessment_responses_list' AND object_id = OBJECT_ID(N'crm.assessment_responses'))
CREATE INDEX IX_crm_assessment_responses_list ON crm.assessment_responses (assessment_id, started_at) INCLUDE (status, score, level_id);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_assessment_responses_email' AND object_id = OBJECT_ID(N'crm.assessment_responses'))
CREATE INDEX IX_crm_assessment_responses_email ON crm.assessment_responses (status, email_status, completed_at);
GO

IF OBJECT_ID(N'crm.assessment_answers', N'U') IS NULL
CREATE TABLE crm.assessment_answers (
  response_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_crm_assessment_answers_response REFERENCES crm.assessment_responses (response_id) ON DELETE CASCADE,
  question_id NVARCHAR(40) NOT NULL,
  option_id NVARCHAR(40) NOT NULL,
  points INT NULL,
  answered_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_assessment_answers_at DEFAULT SYSUTCDATETIME(),
  CONSTRAINT PK_crm_assessment_answers PRIMARY KEY (response_id, question_id)
);
GO
