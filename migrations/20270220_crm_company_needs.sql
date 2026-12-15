/*
  Company needs-analysis pages («نموذج تحليل الاحتياج») and company brands.

  - crm.company_pages: a third kind `needs` (/{slug}/{hash}/needs), a `brand_id` shared by every
    page of the same company (logo, colours, font: the page blends Mastery's style with theirs) and
    a `revision` for optimistic edits from the dashboard (copy + form document in config_json).
    Needs pages may have no deal (made by hand for a company before any deal exists).
  - crm.company_brands: one row per company; the logo is stored inline (PNG/WebP/JPEG, <= 512 KB)
    and served by GET /crm/brands/{brand_id}/logo.
  - crm.needs_templates: the default form document the dashboard edits; new pages copy it.
    Empty table = the built-in template (sales/domain/needs_form.DEFAULT_TEMPLATE).
  - crm.needs_responses: the company's answers to one page, saved as a draft on every step and
    locked once submitted (the dashboard can reopen it).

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

IF EXISTS (SELECT 1 FROM sys.check_constraints WHERE name = N'CK_crm_company_pages_kind'
           AND parent_object_id = OBJECT_ID(N'crm.company_pages')
           AND definition NOT LIKE N'%needs%')
  ALTER TABLE crm.company_pages DROP CONSTRAINT CK_crm_company_pages_kind;
GO

IF NOT EXISTS (SELECT 1 FROM sys.check_constraints WHERE name = N'CK_crm_company_pages_kind'
               AND parent_object_id = OBJECT_ID(N'crm.company_pages'))
  ALTER TABLE crm.company_pages ADD CONSTRAINT CK_crm_company_pages_kind
    CHECK (kind IN (N'offer', N'onboarding', N'needs'));
GO

IF COL_LENGTH(N'crm.company_pages', N'brand_id') IS NULL
  ALTER TABLE crm.company_pages ADD brand_id UNIQUEIDENTIFIER NULL;
GO

IF COL_LENGTH(N'crm.company_pages', N'revision') IS NULL
  ALTER TABLE crm.company_pages ADD revision INT NOT NULL
    CONSTRAINT DF_crm_company_pages_revision DEFAULT 1;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_company_pages_brand' AND object_id = OBJECT_ID(N'crm.company_pages'))
CREATE INDEX IX_crm_company_pages_brand ON crm.company_pages (brand_id) WHERE brand_id IS NOT NULL;
GO

IF OBJECT_ID(N'crm.company_brands', N'U') IS NULL
CREATE TABLE crm.company_brands (
  brand_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_crm_company_brands PRIMARY KEY
    CONSTRAINT DF_crm_company_brands_id DEFAULT NEWID(),
  company NVARCHAR(200) NOT NULL,
  slug NVARCHAR(60) NOT NULL,
  website NVARCHAR(300) NULL,
  primary_hex CHAR(7) NULL,
  accent_hex CHAR(7) NULL,
  ink_hex CHAR(7) NULL,
  font_key NVARCHAR(40) NULL,
  logo_bytes VARBINARY(MAX) NULL,
  logo_type NVARCHAR(40) NULL,
  logo_etag CHAR(16) NULL,
  revision INT NOT NULL CONSTRAINT DF_crm_company_brands_revision DEFAULT 1,
  updated_by NVARCHAR(100) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_company_brands_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_company_brands_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_company_brands_slug' AND object_id = OBJECT_ID(N'crm.company_brands'))
CREATE UNIQUE INDEX UX_crm_company_brands_slug ON crm.company_brands (slug);
GO

IF OBJECT_ID(N'crm.needs_templates', N'U') IS NULL
CREATE TABLE crm.needs_templates (
  template_key NVARCHAR(40) NOT NULL CONSTRAINT PK_crm_needs_templates PRIMARY KEY,
  title NVARCHAR(200) NOT NULL,
  doc_json NVARCHAR(MAX) NOT NULL,
  revision INT NOT NULL CONSTRAINT DF_crm_needs_templates_revision DEFAULT 1,
  updated_by NVARCHAR(100) NULL,
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_needs_templates_updated DEFAULT SYSUTCDATETIME()
);
GO

IF OBJECT_ID(N'crm.needs_responses', N'U') IS NULL
CREATE TABLE crm.needs_responses (
  response_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_crm_needs_responses PRIMARY KEY
    CONSTRAINT DF_crm_needs_responses_id DEFAULT NEWID(),
  page_hash CHAR(12) COLLATE Latin1_General_CS_AS NOT NULL,
  answers_json NVARCHAR(MAX) NOT NULL CONSTRAINT DF_crm_needs_responses_answers DEFAULT N'{}',
  current_step NVARCHAR(40) NULL,
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_needs_responses_status DEFAULT N'draft',
  progress_pct INT NOT NULL CONSTRAINT DF_crm_needs_responses_progress DEFAULT 0,
  revision INT NOT NULL CONSTRAINT DF_crm_needs_responses_revision DEFAULT 1,
  respondent_name NVARCHAR(200) NULL,
  respondent_email NVARCHAR(320) NULL,
  source_ip NVARCHAR(64) NULL,
  submitted_at DATETIME2(7) NULL,
  notified_at DATETIME2(7) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_needs_responses_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_needs_responses_updated DEFAULT SYSUTCDATETIME(),
  CONSTRAINT CK_crm_needs_responses_status CHECK (status IN (N'draft', N'submitted'))
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_needs_responses_page' AND object_id = OBJECT_ID(N'crm.needs_responses'))
CREATE UNIQUE INDEX UX_crm_needs_responses_page ON crm.needs_responses (page_hash);
GO
