/*
  Personalized company pages on the B2B landing (business.sales.emasteryacademy.com):
  the price offer «عرض السعر» at /{slug}/{hash} and the onboarding page at /{slug}/{hash}/onboarding.

  - crm.company_pages: one live page per Bitrix deal and kind (offer | onboarding). `hash` is the
    unguessable 12-character public key; `config_json` holds what the page shows (users, years,
    rep discount, rep card, quote number, validity, won date). Created by CompanyPageService when a
    deal enters the proposal / won stages (sales/application/company_pages.py).

  Same table as the B2C backend (migrations/20270120_crm_company_pages.sql there), so the cutover
  copies rows as they are. `bitrix_deal_id` keeps the B2C column name (the CRM deal id).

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

IF OBJECT_ID(N'crm.company_pages', N'U') IS NULL
CREATE TABLE crm.company_pages (
  page_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_crm_company_pages PRIMARY KEY
    CONSTRAINT DF_crm_company_pages_id DEFAULT NEWID(),
  page_hash CHAR(12) COLLATE Latin1_General_CS_AS NOT NULL,
  kind NVARCHAR(20) NOT NULL,
  bitrix_deal_id INT NULL,
  lead_id UNIQUEIDENTIFIER NULL,
  company NVARCHAR(200) NOT NULL,
  slug NVARCHAR(60) NOT NULL,
  config_json NVARCHAR(MAX) NOT NULL CONSTRAINT DF_crm_company_pages_config DEFAULT N'{}',
  views INT NOT NULL CONSTRAINT DF_crm_company_pages_views DEFAULT 0,
  first_viewed_at DATETIME2(7) NULL,
  last_viewed_at DATETIME2(7) NULL,
  revoked_at DATETIME2(7) NULL,
  created_by NVARCHAR(100) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_company_pages_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_company_pages_updated DEFAULT SYSUTCDATETIME(),
  CONSTRAINT CK_crm_company_pages_kind CHECK (kind IN (N'offer', N'onboarding'))
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_company_pages_hash' AND object_id = OBJECT_ID(N'crm.company_pages'))
CREATE UNIQUE INDEX UX_crm_company_pages_hash ON crm.company_pages (page_hash);
GO

-- One live (not revoked) page per deal and kind.
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_company_pages_deal_kind' AND object_id = OBJECT_ID(N'crm.company_pages'))
CREATE UNIQUE INDEX UX_crm_company_pages_deal_kind ON crm.company_pages (bitrix_deal_id, kind)
  WHERE bitrix_deal_id IS NOT NULL AND revoked_at IS NULL;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_company_pages_lead' AND object_id = OBJECT_ID(N'crm.company_pages'))
CREATE INDEX IX_crm_company_pages_lead ON crm.company_pages (lead_id, kind) WHERE lead_id IS NOT NULL;
GO
