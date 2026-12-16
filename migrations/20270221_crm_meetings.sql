/*
  Staff-scheduled Google Meet meetings.

  - crm.google_accounts: one connected Google account per CRM user (the meeting host). The refresh
    token is encrypted by the backend (GOOGLE_TOKEN_KEY, Fernet); it is never returned by the API.
  - crm.google_oauth_states: one-time OAuth states (hashed, 10 minutes) with the PKCE verifier.
  - crm.meetings: one row per scheduled meeting of a lead or deal. The CRM keeps the date and the
    link; this row keeps the calendar event behind them. At most one `scheduled` row per record.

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

IF OBJECT_ID(N'crm.google_accounts', N'U') IS NULL
CREATE TABLE crm.google_accounts (
  crm_user_id INT NOT NULL CONSTRAINT PK_crm_google_accounts PRIMARY KEY,
  google_email NVARCHAR(320) NOT NULL,
  refresh_token_enc NVARCHAR(2000) NOT NULL,
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_google_accounts_status DEFAULT N'connected',
  last_error NVARCHAR(400) NULL,
  connected_by NVARCHAR(320) NULL,
  connected_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_google_accounts_connected DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_google_accounts_updated DEFAULT SYSUTCDATETIME(),
  CONSTRAINT CK_crm_google_accounts_status CHECK (status IN (N'connected', N'reconnect_needed'))
);
GO

IF OBJECT_ID(N'crm.google_oauth_states', N'U') IS NULL
CREATE TABLE crm.google_oauth_states (
  state_hash CHAR(64) NOT NULL CONSTRAINT PK_crm_google_oauth_states PRIMARY KEY,
  crm_user_id INT NOT NULL,
  code_verifier NVARCHAR(128) NOT NULL,
  created_by NVARCHAR(320) NULL,
  expires_at DATETIME2(7) NOT NULL
);
GO

IF OBJECT_ID(N'crm.meetings', N'U') IS NULL
CREATE TABLE crm.meetings (
  meeting_id CHAR(32) NOT NULL CONSTRAINT PK_crm_meetings PRIMARY KEY,
  entity NVARCHAR(10) NOT NULL,
  bitrix_id INT NOT NULL,
  lead_id UNIQUEIDENTIFIER NULL,
  customer_name NVARCHAR(200) NULL,
  company NVARCHAR(200) NULL,
  host_user_id INT NOT NULL,
  start_at DATETIME2(0) NOT NULL,          -- UTC
  duration_minutes INT NOT NULL,
  title NVARCHAR(200) NOT NULL,
  agenda NVARCHAR(2000) NULL,
  guests_json NVARCHAR(MAX) NOT NULL CONSTRAINT DF_crm_meetings_guests DEFAULT N'[]',
  google_event_id NVARCHAR(64) NULL,
  event_url NVARCHAR(500) NULL,
  meet_link NVARCHAR(300) NULL,
  status NVARCHAR(20) NOT NULL CONSTRAINT DF_crm_meetings_status DEFAULT N'scheduled',
  source NVARCHAR(20) NOT NULL,
  crm_synced BIT NOT NULL CONSTRAINT DF_crm_meetings_crm_synced DEFAULT 0,
  last_error NVARCHAR(400) NULL,
  revision INT NOT NULL CONSTRAINT DF_crm_meetings_revision DEFAULT 1,
  created_by NVARCHAR(320) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_meetings_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(7) NOT NULL CONSTRAINT DF_crm_meetings_updated DEFAULT SYSUTCDATETIME(),
  CONSTRAINT CK_crm_meetings_entity CHECK (entity IN (N'lead', N'deal')),
  CONSTRAINT CK_crm_meetings_status CHECK (status IN (N'scheduled', N'done', N'cancelled', N'failed')),
  CONSTRAINT CK_crm_meetings_source CHECK (source IN (N'dashboard', N'bitrix', N'ai'))
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_crm_meetings_active' AND object_id = OBJECT_ID(N'crm.meetings'))
CREATE UNIQUE INDEX UX_crm_meetings_active ON crm.meetings (entity, bitrix_id) WHERE status = N'scheduled';
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_crm_meetings_start' AND object_id = OBJECT_ID(N'crm.meetings'))
CREATE INDEX IX_crm_meetings_start ON crm.meetings (start_at) INCLUDE (status, host_user_id);
GO
