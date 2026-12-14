/*
  Outbound webhooks: partners subscribe a URL to integration events and receive signed POSTs.

  - platform.webhook_subscriptions: name, https URL, events (JSON array of event names, or ["*"]),
    active switch. The signing secret is never stored: it is derived from B2B_WEBHOOKS_SIGNING_KEY
    (falls back to IDENTITY_JWT_SECRET), the subscription id and `secret_version`. Rotating bumps the
    version and shows the new secret once.
  - platform.webhook_deliveries: one row per (subscription, event key): status, attempts, last HTTP
    status and error. Deliveries go through the outbox (subscriber app.platform.webhooks:deliver),
    which retries with back-off; a delivery already `done` is never sent again.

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

IF SCHEMA_ID(N'platform') IS NULL
    EXEC(N'CREATE SCHEMA platform');
GO

IF OBJECT_ID(N'platform.webhook_subscriptions', N'U') IS NULL
CREATE TABLE platform.webhook_subscriptions (
  subscription_id UNIQUEIDENTIFIER NOT NULL CONSTRAINT PK_platform_webhook_subscriptions PRIMARY KEY
    CONSTRAINT DF_platform_webhook_subscriptions_id DEFAULT NEWID(),
  name NVARCHAR(120) NOT NULL,
  url NVARCHAR(500) NOT NULL,
  events_json NVARCHAR(2000) NOT NULL CONSTRAINT DF_platform_webhook_subscriptions_events DEFAULT N'["*"]',
  active BIT NOT NULL CONSTRAINT DF_platform_webhook_subscriptions_active DEFAULT 1,
  secret_version INT NOT NULL CONSTRAINT DF_platform_webhook_subscriptions_secret_version DEFAULT 1,
  created_by UNIQUEIDENTIFIER NULL,
  created_at DATETIME2(3) NOT NULL CONSTRAINT DF_platform_webhook_subscriptions_created_at DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(3) NOT NULL CONSTRAINT DF_platform_webhook_subscriptions_updated_at DEFAULT SYSUTCDATETIME(),
  deleted_at DATETIME2(3) NULL
);
GO

IF OBJECT_ID(N'platform.webhook_deliveries', N'U') IS NULL
CREATE TABLE platform.webhook_deliveries (
  delivery_id BIGINT IDENTITY(1, 1) NOT NULL CONSTRAINT PK_platform_webhook_deliveries PRIMARY KEY,
  subscription_id UNIQUEIDENTIFIER NOT NULL,
  event_name NVARCHAR(120) NOT NULL,
  event_key NVARCHAR(200) NOT NULL,
  status NVARCHAR(16) NOT NULL CONSTRAINT DF_platform_webhook_deliveries_status DEFAULT N'failed',
  attempts INT NOT NULL CONSTRAINT DF_platform_webhook_deliveries_attempts DEFAULT 0,
  response_status INT NULL,
  error NVARCHAR(1000) NULL,
  duration_ms INT NULL,
  created_at DATETIME2(3) NOT NULL CONSTRAINT DF_platform_webhook_deliveries_created_at DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(3) NOT NULL CONSTRAINT DF_platform_webhook_deliveries_updated_at DEFAULT SYSUTCDATETIME(),
  CONSTRAINT UQ_platform_webhook_deliveries UNIQUE (subscription_id, event_key),
  CONSTRAINT CK_platform_webhook_deliveries_status CHECK (status IN (N'done', N'failed'))
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_platform_webhook_deliveries_recent'
               AND object_id = OBJECT_ID(N'platform.webhook_deliveries'))
CREATE INDEX IX_platform_webhook_deliveries_recent
  ON platform.webhook_deliveries (subscription_id, updated_at DESC) INCLUDE (status, response_status);
GO
