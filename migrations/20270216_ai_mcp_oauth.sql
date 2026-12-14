/*
  AI access for the B2B admin: an MCP endpoint (/mcp) that Claude, ChatGPT and other MCP clients reach
  with a personal access token or through OAuth 2.1 (app/core/mcp, app/ai).

  - iam.ai_tokens            Personal access tokens (kind = pat) and OAuth access tokens (kind = oauth).
                             Only a SHA-256 hash is stored. expires_at NULL = never expires.
                             full_access = every scope the admin holds (scopes_json = ["*"]).
  - iam.oauth_clients        OAuth clients: dynamically registered (RFC 7591) or client ID metadata
                             documents (CIMD, client_id is an https URL). Client secrets are never stored.
  - iam.oauth_auth_requests  /authorize requests waiting for the admin's consent (10 minutes).
  - iam.oauth_grants         A connected app = one admin + one client + the consented scopes.
                             Revoking a grant stops its access and refresh tokens at once.
  - iam.oauth_codes          Single-use authorization codes (hashed, 5 minutes).
  - iam.oauth_refresh_tokens Rotating refresh tokens (hashed). expires_at NULL = never expires;
                             reusing a rotated one revokes the grant.
*/

IF SCHEMA_ID(N'iam') IS NULL
    EXEC(N'CREATE SCHEMA iam');
GO

SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET QUOTED_IDENTIFIER ON;
SET NUMERIC_ROUNDABORT OFF;

IF OBJECT_ID(N'iam.oauth_clients', N'U') IS NULL
CREATE TABLE iam.oauth_clients (
  client_id NVARCHAR(400) NOT NULL CONSTRAINT PK_iam_oauth_clients PRIMARY KEY,
  client_name NVARCHAR(200) NULL,
  source NVARCHAR(10) NOT NULL CONSTRAINT DF_iam_oauth_clients_source DEFAULT N'dcr'
    CONSTRAINT CK_iam_oauth_clients_source CHECK (source IN (N'dcr', N'cimd')),
  metadata_json NVARCHAR(MAX) NOT NULL
    CONSTRAINT CK_iam_oauth_clients_metadata_json CHECK (ISJSON(metadata_json) = 1),
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_iam_oauth_clients_created DEFAULT SYSUTCDATETIME(),
  last_seen_at DATETIME2(7) NULL
);
GO

IF OBJECT_ID(N'iam.oauth_auth_requests', N'U') IS NULL
CREATE TABLE iam.oauth_auth_requests (
  request_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT DF_iam_oauth_auth_requests_id DEFAULT NEWID()
    CONSTRAINT PK_iam_oauth_auth_requests PRIMARY KEY,
  client_id NVARCHAR(400) NOT NULL
    CONSTRAINT FK_iam_oauth_auth_requests_client REFERENCES iam.oauth_clients(client_id) ON DELETE CASCADE,
  params_json NVARCHAR(MAX) NOT NULL
    CONSTRAINT CK_iam_oauth_auth_requests_params_json CHECK (ISJSON(params_json) = 1),
  expires_at DATETIME2(7) NOT NULL,
  decided_at DATETIME2(7) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_iam_oauth_auth_requests_created DEFAULT SYSUTCDATETIME()
);
GO

IF OBJECT_ID(N'iam.oauth_grants', N'U') IS NULL
CREATE TABLE iam.oauth_grants (
  grant_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT DF_iam_oauth_grants_id DEFAULT NEWID()
    CONSTRAINT PK_iam_oauth_grants PRIMARY KEY,
  admin_user_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_iam_oauth_grants_admin REFERENCES iam.admin_users(admin_user_id) ON DELETE CASCADE,
  client_id NVARCHAR(400) NOT NULL
    CONSTRAINT FK_iam_oauth_grants_client REFERENCES iam.oauth_clients(client_id),
  scopes_json NVARCHAR(MAX) NOT NULL
    CONSTRAINT CK_iam_oauth_grants_scopes_json CHECK (ISJSON(scopes_json) = 1),
  resource NVARCHAR(400) NULL,
  capabilities_json NVARCHAR(400) NULL,
  tool_groups_json NVARCHAR(MAX) NULL,
  full_access BIT NOT NULL CONSTRAINT DF_iam_oauth_grants_full DEFAULT 0,
  never_expires BIT NOT NULL CONSTRAINT DF_iam_oauth_grants_never DEFAULT 0,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_iam_oauth_grants_created DEFAULT SYSUTCDATETIME(),
  last_used_at DATETIME2(7) NULL,
  revoked_at DATETIME2(7) NULL,
  revoked_reason NVARCHAR(40) NULL
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_iam_oauth_grants_admin' AND object_id = OBJECT_ID(N'iam.oauth_grants'))
CREATE INDEX IX_iam_oauth_grants_admin ON iam.oauth_grants(admin_user_id, created_at DESC);
GO

IF OBJECT_ID(N'iam.oauth_codes', N'U') IS NULL
CREATE TABLE iam.oauth_codes (
  code_hash CHAR(64) NOT NULL CONSTRAINT PK_iam_oauth_codes PRIMARY KEY,
  grant_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_iam_oauth_codes_grant REFERENCES iam.oauth_grants(grant_id) ON DELETE CASCADE,
  client_id NVARCHAR(400) NOT NULL,
  params_json NVARCHAR(MAX) NOT NULL
    CONSTRAINT CK_iam_oauth_codes_params_json CHECK (ISJSON(params_json) = 1),
  expires_at DATETIME2(7) NOT NULL,
  used_at DATETIME2(7) NULL
);
GO

IF OBJECT_ID(N'iam.oauth_refresh_tokens', N'U') IS NULL
CREATE TABLE iam.oauth_refresh_tokens (
  token_hash CHAR(64) NOT NULL CONSTRAINT PK_iam_oauth_refresh_tokens PRIMARY KEY,
  grant_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_iam_oauth_refresh_tokens_grant REFERENCES iam.oauth_grants(grant_id) ON DELETE CASCADE,
  client_id NVARCHAR(400) NOT NULL,
  scopes_json NVARCHAR(MAX) NOT NULL
    CONSTRAINT CK_iam_oauth_refresh_tokens_scopes_json CHECK (ISJSON(scopes_json) = 1),
  resource NVARCHAR(400) NULL,
  expires_at DATETIME2(7) NULL,
  rotated_at DATETIME2(7) NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_iam_oauth_refresh_tokens_created DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_iam_oauth_refresh_tokens_grant' AND object_id = OBJECT_ID(N'iam.oauth_refresh_tokens'))
CREATE INDEX IX_iam_oauth_refresh_tokens_grant ON iam.oauth_refresh_tokens(grant_id);
GO

IF OBJECT_ID(N'iam.ai_tokens', N'U') IS NULL
CREATE TABLE iam.ai_tokens (
  token_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT DF_iam_ai_tokens_id DEFAULT NEWID()
    CONSTRAINT PK_iam_ai_tokens PRIMARY KEY,
  admin_user_id UNIQUEIDENTIFIER NOT NULL
    CONSTRAINT FK_iam_ai_tokens_admin REFERENCES iam.admin_users(admin_user_id) ON DELETE CASCADE,
  kind NVARCHAR(10) NOT NULL CONSTRAINT DF_iam_ai_tokens_kind DEFAULT N'pat'
    CONSTRAINT CK_iam_ai_tokens_kind CHECK (kind IN (N'pat', N'oauth')),
  name NVARCHAR(120) NOT NULL,
  token_prefix NVARCHAR(16) NOT NULL,
  token_hash CHAR(64) NOT NULL,
  scopes_json NVARCHAR(MAX) NOT NULL CONSTRAINT DF_iam_ai_tokens_scopes DEFAULT N'[]'
    CONSTRAINT CK_iam_ai_tokens_scopes_json CHECK (ISJSON(scopes_json) = 1),
  capabilities_json NVARCHAR(400) NULL,
  tool_groups_json NVARCHAR(MAX) NULL,
  full_access BIT NOT NULL CONSTRAINT DF_iam_ai_tokens_full DEFAULT 0,
  grant_id UNIQUEIDENTIFIER NULL
    CONSTRAINT FK_iam_ai_tokens_grant REFERENCES iam.oauth_grants(grant_id),
  expires_at DATETIME2(7) NULL,
  last_used_at DATETIME2(7) NULL,
  last_client NVARCHAR(120) NULL,
  revoked_at DATETIME2(7) NULL,
  revoked_by UNIQUEIDENTIFIER NULL,
  created_at DATETIME2(7) NOT NULL CONSTRAINT DF_iam_ai_tokens_created DEFAULT SYSUTCDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'UX_iam_ai_tokens_hash' AND object_id = OBJECT_ID(N'iam.ai_tokens'))
CREATE UNIQUE INDEX UX_iam_ai_tokens_hash ON iam.ai_tokens(token_hash);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_iam_ai_tokens_admin' AND object_id = OBJECT_ID(N'iam.ai_tokens'))
CREATE INDEX IX_iam_ai_tokens_admin ON iam.ai_tokens(admin_user_id, created_at DESC);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_iam_ai_tokens_grant' AND object_id = OBJECT_ID(N'iam.ai_tokens'))
CREATE INDEX IX_iam_ai_tokens_grant ON iam.ai_tokens(grant_id) WHERE grant_id IS NOT NULL;
GO
