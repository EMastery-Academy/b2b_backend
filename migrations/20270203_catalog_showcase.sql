/*
  B2B showcase content for the public business page.

  Three marketing-owned tables:
  - catalog.b2b_companies: trusted companies shown as a logo wall (published flag is editorial).
  - catalog.b2b_stories:   success stories / graduate reviews (YouTube-backed) and company cases.
  - catalog.b2b_stats:     landing-page counters; `source` lets a counter stay live or be a static number.

  B2B catalog data (courses, categories, consultancies) is read from the `legacy` mirror and is
  not copied here. Company/user PII (MAS_B2B_Subscription, MAS_B2B_Departments, contacts) is
  never stored in these tables: only the public-facing name, logo and website.

  Seeded by scripts/seed_b2b_showcase.py; edited through /api/v1/admin/b2b.
*/

IF SCHEMA_ID(N'catalog') IS NULL
    EXEC(N'CREATE SCHEMA catalog');
GO

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;

IF OBJECT_ID(N'catalog.b2b_companies', N'U') IS NULL
CREATE TABLE catalog.b2b_companies (
  company_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT DF_b2b_companies_id DEFAULT NEWID()
    CONSTRAINT PK_b2b_companies PRIMARY KEY,
  legacy_company_id INT NULL,
  name NVARCHAR(200) NOT NULL,
  name_en NVARCHAR(200) NULL,
  industry NVARCHAR(120) NULL,
  country NVARCHAR(120) NULL,
  logo_url NVARCHAR(1000) NULL,
  website_url NVARCHAR(500) NULL,
  quote NVARCHAR(1000) NULL,
  is_featured BIT NOT NULL CONSTRAINT DF_b2b_companies_featured DEFAULT 0,
  is_published BIT NOT NULL CONSTRAINT DF_b2b_companies_published DEFAULT 0,
  sort_order INT NOT NULL CONSTRAINT DF_b2b_companies_sort DEFAULT 0,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_b2b_companies_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_b2b_companies_updated DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'UX_b2b_companies_legacy_company' AND object_id = OBJECT_ID(N'catalog.b2b_companies')
)
CREATE UNIQUE INDEX UX_b2b_companies_legacy_company
ON catalog.b2b_companies(legacy_company_id)
WHERE legacy_company_id IS NOT NULL;
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'IX_b2b_companies_published' AND object_id = OBJECT_ID(N'catalog.b2b_companies')
)
CREATE INDEX IX_b2b_companies_published
ON catalog.b2b_companies(is_published, is_featured, sort_order)
INCLUDE (name, logo_url, industry, country, website_url, quote);
GO


IF OBJECT_ID(N'catalog.b2b_stories', N'U') IS NULL
CREATE TABLE catalog.b2b_stories (
  story_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT DF_b2b_stories_id DEFAULT NEWID()
    CONSTRAINT PK_b2b_stories PRIMARY KEY,
  kind NVARCHAR(32) NOT NULL
    CONSTRAINT CK_b2b_stories_kind
    CHECK (kind IN (N'company_case', N'video_review', N'graduate_review', N'review')),
  title NVARCHAR(300) NOT NULL,
  summary NVARCHAR(1000) NULL,
  youtube_video_id NVARCHAR(32) NULL,
  video_url NVARCHAR(500) NULL,
  thumbnail_url NVARCHAR(1000) NULL,
  duration_seconds INT NULL,
  views_count INT NULL,
  likes_count INT NULL,
  company_id UNIQUEIDENTIFIER NULL,
  course_title NVARCHAR(300) NULL,
  is_featured BIT NOT NULL CONSTRAINT DF_b2b_stories_featured DEFAULT 0,
  is_published BIT NOT NULL CONSTRAINT DF_b2b_stories_published DEFAULT 0,
  sort_order INT NOT NULL CONSTRAINT DF_b2b_stories_sort DEFAULT 0,
  published_at DATETIME2(7) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_b2b_stories_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_b2b_stories_updated DEFAULT SYSUTCDATETIME(),
  CONSTRAINT FK_b2b_stories_company FOREIGN KEY (company_id)
    REFERENCES catalog.b2b_companies(company_id) ON DELETE SET NULL
);
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'UX_b2b_stories_youtube' AND object_id = OBJECT_ID(N'catalog.b2b_stories')
)
CREATE UNIQUE INDEX UX_b2b_stories_youtube
ON catalog.b2b_stories(youtube_video_id)
WHERE youtube_video_id IS NOT NULL;
GO

IF NOT EXISTS (
  SELECT 1 FROM sys.indexes
  WHERE name = N'IX_b2b_stories_published' AND object_id = OBJECT_ID(N'catalog.b2b_stories')
)
CREATE INDEX IX_b2b_stories_published
ON catalog.b2b_stories(is_published, is_featured, sort_order, published_at DESC)
INCLUDE (kind, title, youtube_video_id, thumbnail_url, duration_seconds);
GO


IF OBJECT_ID(N'catalog.b2b_stats', N'U') IS NULL
CREATE TABLE catalog.b2b_stats (
  stat_key NVARCHAR(60) NOT NULL CONSTRAINT PK_b2b_stats PRIMARY KEY,
  label_ar NVARCHAR(120) NOT NULL,
  label_en NVARCHAR(120) NULL,
  source NVARCHAR(24) NOT NULL
    CONSTRAINT DF_b2b_stats_source DEFAULT N'static'
    CONSTRAINT CK_b2b_stats_source
    CHECK (source IN (N'static', N'programs', N'categories', N'companies', N'consultancies', N'lessons')),
  value BIGINT NULL,
  suffix NVARCHAR(16) NULL,
  sort_order INT NOT NULL CONSTRAINT DF_b2b_stats_sort DEFAULT 0,
  is_published BIT NOT NULL CONSTRAINT DF_b2b_stats_published DEFAULT 1,
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_b2b_stats_updated DEFAULT SYSUTCDATETIME()
);
GO

/* Default counters. `source` rows are computed at read time; `static` rows keep their value. */
IF NOT EXISTS (SELECT 1 FROM catalog.b2b_stats WHERE stat_key = N'programs')
INSERT INTO catalog.b2b_stats (stat_key, label_ar, label_en, source, value, suffix, sort_order)
VALUES (N'programs', N'برنامج تدريبي', N'training programs', N'programs', NULL, N'+', 10);
GO

IF NOT EXISTS (SELECT 1 FROM catalog.b2b_stats WHERE stat_key = N'categories')
INSERT INTO catalog.b2b_stats (stat_key, label_ar, label_en, source, value, suffix, sort_order)
VALUES (N'categories', N'مجال تدريبي', N'training fields', N'categories', NULL, NULL, 20);
GO

IF NOT EXISTS (SELECT 1 FROM catalog.b2b_stats WHERE stat_key = N'lessons')
INSERT INTO catalog.b2b_stats (stat_key, label_ar, label_en, source, value, suffix, sort_order)
VALUES (N'lessons', N'درس تدريبي', N'lessons', N'lessons', NULL, N'+', 30);
GO

IF NOT EXISTS (SELECT 1 FROM catalog.b2b_stats WHERE stat_key = N'companies')
INSERT INTO catalog.b2b_stats (stat_key, label_ar, label_en, source, value, suffix, sort_order)
VALUES (N'companies', N'شركة تثق بنا', N'trusted companies', N'companies', NULL, N'+', 40);
GO

IF NOT EXISTS (SELECT 1 FROM catalog.b2b_stats WHERE stat_key = N'consultancies')
INSERT INTO catalog.b2b_stats (stat_key, label_ar, label_en, source, value, suffix, sort_order)
VALUES (N'consultancies', N'استشارة متخصصة', N'expert consultations', N'consultancies', NULL, NULL, 50);
GO

IF NOT EXISTS (SELECT 1 FROM catalog.b2b_stats WHERE stat_key = N'learners')
INSERT INTO catalog.b2b_stats (stat_key, label_ar, label_en, source, value, suffix, sort_order)
VALUES (N'learners', N'متدرب', N'learners', N'static', 8695, N'+', 60);
GO

IF NOT EXISTS (SELECT 1 FROM catalog.b2b_stats WHERE stat_key = N'departments')
INSERT INTO catalog.b2b_stats (stat_key, label_ar, label_en, source, value, suffix, sort_order)
VALUES (N'departments', N'قسم دربناه', N'trained departments', N'static', 611, N'+', 70);
GO

IF NOT EXISTS (SELECT 1 FROM catalog.b2b_stats WHERE stat_key = N'episodes')
INSERT INTO catalog.b2b_stats (stat_key, label_ar, label_en, source, value, suffix, sort_order)
VALUES (N'episodes', N'حلقة من كرسي ماستري', N'podcast episodes', N'static', 31, NULL, 80);
GO
