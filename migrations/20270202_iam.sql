/*
  Admin identity: users (scopes inline, comma list), sessions (rotating refresh token hashes),
  service API keys (prefix + HMAC hash; the key itself is shown once) and the audit log.
*/

IF SCHEMA_ID(N'iam') IS NULL
    EXEC(N'CREATE SCHEMA iam');
GO

IF OBJECT_ID(N'iam.admin_users', N'U') IS NULL
CREATE TABLE iam.admin_users (
  admin_user_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT PK_identity_admin_users PRIMARY KEY
    CONSTRAINT DF_identity_admin_users_id DEFAULT NEWSEQUENTIALID(),
  email NVARCHAR(320) NOT NULL CONSTRAINT UQ_identity_admin_users_email UNIQUE,
  full_name NVARCHAR(200) NULL,
  password_hash NVARCHAR(300) NOT NULL,
  scopes NVARCHAR(2000) NOT NULL CONSTRAINT DF_identity_admin_users_scopes DEFAULT N'',
  status NVARCHAR(16) NOT NULL CONSTRAINT DF_identity_admin_users_status DEFAULT N'active',
  created_at DATETIME2(3) NOT NULL CONSTRAINT DF_identity_admin_users_created DEFAULT SYSUTCDATETIME(),
  updated_at DATETIME2(3) NOT NULL CONSTRAINT DF_identity_admin_users_updated DEFAULT SYSUTCDATETIME(),
  last_login_at DATETIME2(3) NULL,
  CONSTRAINT CK_identity_admin_users_status CHECK (status IN (N'active', N'disabled'))
);
GO

IF OBJECT_ID(N'iam.sessions', N'U') IS NULL
CREATE TABLE iam.sessions (
  session_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT PK_identity_sessions PRIMARY KEY
    CONSTRAINT DF_identity_sessions_id DEFAULT NEWSEQUENTIALID(),
  admin_user_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_identity_sessions_user REFERENCES iam.admin_users (admin_user_id),
  refresh_hash CHAR(64) NOT NULL CONSTRAINT UQ_identity_sessions_refresh UNIQUE,
  expires_at DATETIME2(3) NOT NULL,
  created_at DATETIME2(3) NOT NULL CONSTRAINT DF_identity_sessions_created DEFAULT SYSUTCDATETIME(),
  rotated_at DATETIME2(3) NULL,
  revoked_at DATETIME2(3) NULL
);
GO

IF OBJECT_ID(N'iam.api_keys', N'U') IS NULL
CREATE TABLE iam.api_keys (
  api_key_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT PK_identity_api_keys PRIMARY KEY
    CONSTRAINT DF_identity_api_keys_id DEFAULT NEWSEQUENTIALID(),
  name NVARCHAR(120) NOT NULL,
  prefix CHAR(8) NOT NULL CONSTRAINT UQ_identity_api_keys_prefix UNIQUE,
  key_hash CHAR(64) NOT NULL,
  scopes NVARCHAR(2000) NOT NULL,
  created_by UNIQUEIDENTIFIER NULL,
  created_at DATETIME2(3) NOT NULL CONSTRAINT DF_identity_api_keys_created DEFAULT SYSUTCDATETIME(),
  last_used_at DATETIME2(3) NULL,
  revoked_at DATETIME2(3) NULL
);
GO

IF OBJECT_ID(N'iam.audit_log', N'U') IS NULL
CREATE TABLE iam.audit_log (
  audit_id BIGINT IDENTITY(1, 1) NOT NULL CONSTRAINT PK_identity_audit_log PRIMARY KEY,
  occurred_at DATETIME2(3) NOT NULL CONSTRAINT DF_identity_audit_log_at DEFAULT SYSUTCDATETIME(),
  actor_kind NVARCHAR(16) NOT NULL,
  actor_id UNIQUEIDENTIFIER NULL,
  action NVARCHAR(120) NOT NULL,
  entity_type NVARCHAR(60) NOT NULL,
  entity_id NVARCHAR(100) NULL,
  before_json NVARCHAR(MAX) NULL,
  after_json NVARCHAR(MAX) NULL
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_identity_audit_entity' AND object_id = OBJECT_ID(N'iam.audit_log'))
CREATE INDEX IX_identity_audit_entity ON iam.audit_log (entity_type, audit_id DESC);
GO
