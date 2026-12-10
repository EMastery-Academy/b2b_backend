/*
  Local copy of the B2B library's source tables (app/modules/catalog/infrastructure/source_sync.py).

  The worker's `catalog` module copies the LMS mirror tables the library reads (legacy.B2B_*,
  legacy.MAS_*) and two columns of b2c.instructors from B2C's database into this database, under
  the same schema and table names, so the library's queries run unchanged on the copy. The copied
  tables are created by the sync from the source's column definitions; only this status table is
  created here. Trainer and instructor contact details (email, phone, birth date, CV) are never
  copied: only the columns the library shows.
*/

IF SCHEMA_ID(N'catalog') IS NULL
    EXEC(N'CREATE SCHEMA catalog');
GO

IF OBJECT_ID(N'catalog.source_sync', N'U') IS NULL
CREATE TABLE catalog.source_sync (
  table_name NVARCHAR(260) NOT NULL CONSTRAINT PK_catalog_source_sync PRIMARY KEY,
  row_count INT NULL,
  synced_at DATETIME2(3) NULL,
  attempted_at DATETIME2(3) NOT NULL CONSTRAINT DF_catalog_source_sync_attempted DEFAULT SYSUTCDATETIME(),
  error NVARCHAR(2000) NULL
);
GO
