/*
  Company pages: one row per open, so the dashboard can show opens per day.

  crm.company_pages.views stays the total (it also counts the opens from before this table).
  Idempotent.
*/

SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

IF OBJECT_ID(N'crm.company_page_views', N'U') IS NULL
CREATE TABLE crm.company_page_views (
  view_id BIGINT IDENTITY(1, 1) NOT NULL CONSTRAINT PK_crm_company_page_views PRIMARY KEY,
  page_hash CHAR(12) COLLATE Latin1_General_CS_AS NOT NULL,
  viewed_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_company_page_views_at DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_company_page_views_page' AND object_id = OBJECT_ID(N'crm.company_page_views'))
CREATE INDEX IX_crm_company_page_views_page ON crm.company_page_views (page_hash, viewed_at);
GO
