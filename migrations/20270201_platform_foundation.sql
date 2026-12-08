/*
  Platform foundation for the B2B backend database (mastery_b2b).

  - platform.schema_migrations: one row per applied migration file (scripts/apply_sql_migration.py
    --record / --pending / --baseline / --detect). Rows are bookkeeping; every migration stays idempotent.
  - platform.outbox: integration events, one row per (event, subscriber); delivered by the outbox
    worker module (app/platform/outbox.py).
*/

IF SCHEMA_ID(N'platform') IS NULL
    EXEC(N'CREATE SCHEMA platform');
GO

IF OBJECT_ID(N'platform.schema_migrations', N'U') IS NULL
CREATE TABLE platform.schema_migrations (
  filename NVARCHAR(200) NOT NULL
    CONSTRAINT PK_platform_schema_migrations PRIMARY KEY,
  checksum CHAR(64) NULL,
  applied_at DATETIME2(0) NOT NULL
    CONSTRAINT DF_platform_schema_migrations_applied_at DEFAULT SYSUTCDATETIME(),
  applied_by NVARCHAR(100) NOT NULL
    CONSTRAINT DF_platform_schema_migrations_applied_by DEFAULT N'apply_sql_migration',
  baseline BIT NOT NULL
    CONSTRAINT DF_platform_schema_migrations_baseline DEFAULT 0
);
GO

IF OBJECT_ID(N'platform.outbox', N'U') IS NULL
CREATE TABLE platform.outbox (
  outbox_id BIGINT IDENTITY(1, 1) NOT NULL CONSTRAINT PK_platform_outbox PRIMARY KEY,
  event_name NVARCHAR(120) NOT NULL,
  event_key NVARCHAR(200) NOT NULL,
  subscriber NVARCHAR(300) NOT NULL,
  payload_json NVARCHAR(MAX) NOT NULL,
  occurred_at DATETIME2(3) NOT NULL,
  status NVARCHAR(16) NOT NULL CONSTRAINT DF_platform_outbox_status DEFAULT N'pending',
  attempts INT NOT NULL CONSTRAINT DF_platform_outbox_attempts DEFAULT 0,
  available_at DATETIME2(3) NOT NULL CONSTRAINT DF_platform_outbox_available_at DEFAULT SYSUTCDATETIME(),
  locked_until DATETIME2(3) NULL,
  processed_at DATETIME2(3) NULL,
  last_error NVARCHAR(2000) NULL,
  created_at DATETIME2(3) NOT NULL CONSTRAINT DF_platform_outbox_created_at DEFAULT SYSUTCDATETIME(),
  CONSTRAINT UQ_platform_outbox_event_subscriber UNIQUE (event_key, subscriber),
  CONSTRAINT CK_platform_outbox_status CHECK (status IN (N'pending', N'done', N'dead'))
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_platform_outbox_due' AND object_id = OBJECT_ID(N'platform.outbox'))
CREATE INDEX IX_platform_outbox_due ON platform.outbox (status, available_at) INCLUDE (locked_until);
GO
