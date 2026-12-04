# Farmer AI SQLite-to-Neon migration preparation

This workspace prepares the Flask application for Neon PostgreSQL on a
Render-hosted web service and provides offline SQLite migration utilities. It
does not import rows, deploy the application, or write to the SQLite source.
Production import and cutover remain separate approval gates.

## Sensitive-data handling

SQLite backups and exports contain personal and authentication data, including
password hashes, OTP/session data, contact details, and financial records.
Store them in access-controlled, encrypted storage; do not commit or share
them. The backup and export commands require explicit sensitive-data
confirmation. The migration tools never print row contents or credentials.

## Prepared components

- `database/db.py` provides the SQLAlchemy runtime bridge and PostgreSQL
  connection policy. Certificate verification remains the default. Production
  Neon configuration uses `DATABASE_PROVIDER=neon` and `sslmode=verify-full`.
  The `sslmode=require` mode is accepted only for Render's internal PostgreSQL
  URLs used by the explicitly allowlisted migration-test workflow; it encrypts
  traffic but does not authenticate the server certificate.
- `database/migrations/versions/0001_initial_schema.py` is the Alembic baseline.
  It applies the checked-in schema-only DDL at
  `database/migrations/staging/001_initial_schema.sql`. Treat that DDL as
  immutable after release; add future changes as new Alembic revisions.
- Render startup runs `alembic upgrade head` before Gunicorn and requires a
  PostgreSQL `DATABASE_URL`; it will not silently fall back to SQLite.
- `sqlite_backup.py` creates a new SQLite online backup and compares schema,
  row counts, content hashes, integrity, and foreign-key checks.
- `sqlite_export.py` creates a sensitive-data export bundle in a separate
  directory; its default mode is a read-only inventory.
- `postgres_import.py` refuses unapproved destinations and non-empty
  application tables. Its Render import path is limited to an explicitly
  allowlisted database named `farmer_ai_migration_test`; Neon production is not
  an approved target.
- `validate_migration.py` compares row counts, schema, relationships, and
  per-table content hashes. PostgreSQL validation is read-only and requires
  explicit target confirmation.

## Fresh Neon deployment from Render (no SQLite import)

This is the deployment path for a fresh Neon database. It creates the
application schema without copying SQLite users, passwords, or other records.

1. Select or create an empty Neon PostgreSQL database for the deployment.
2. Set its Neon connection URL as the web service's `DATABASE_URL` secret in
   Render. Never put the URL in source, shell history, reports, or chat.
3. Keep `DATABASE_PROVIDER=neon`, `DATABASE_SSL_MODE=verify-full`, and
   `REQUIRE_POSTGRES=true`, as configured in `render.yaml`. Render's start
   command runs `alembic upgrade head` before Gunicorn; startup fails if
   PostgreSQL is not configured.
4. The Render health check targets `/api/health`, which executes `SELECT 1`
   and reports database backend/connectivity without exposing the URL.
5. Do not run `sqlite_export`, `postgres_import`, or any data-copy command for
   this fresh-database path. Keep the existing SQLite file and backups intact.
6. Before requesting deployment approval, test the Neon connection,
   migration, registration/login, and database-backed features against the
   fresh database. Test Gemini with the Render-configured API key without
   exposing that key.

## Backup and offline export

Stop application writes before taking the final migration backup. Choose a new
destination in secure storage; existing files are never overwritten:

```powershell
python -m migration_tools.sqlite_backup `
  --source database\farmer.db `
  --destination C:\secure-backups\farmer-ai-pre-migration.db `
  --confirm-sensitive-backup
```

The command uses SQLite's online backup API, then verifies database integrity,
foreign keys, schema, row counts, and row-content hashes. It does not modify
the source. Do not run this command against the production source as part of
this preparation task.

Inspect the source without exporting records:

```powershell
python -m migration_tools.sqlite_export --source database\farmer.db
```

Create a separate export bundle only after choosing secure storage and
confirming its sensitive contents:

```powershell
python -m migration_tools.sqlite_export `
  --source database\farmer.db `
  --write `
  --confirm-sensitive-export
```

Existing export directories are never overwritten. The source is opened
read-only. Export bundles include ordered rows, schema metadata, NULL counts,
and per-table hashes.

## Local checks

Run the isolated tests with the project's Python environment:

```powershell
python -m unittest discover -s migration_tools\tests -v
python -m unittest test_database_runtime_adapter
```

Offline bundle validation does not require PostgreSQL:

```powershell
python -m migration_tools.validate_migration `
  --export-dir migration_tools\exports\<bundle>
```

Alembic SQL can be generated without connecting, using a dummy test URL:

```powershell
$env:DATABASE_URL = "postgresql+pg8000://migration@localhost/farmer_ai_migration_test?sslmode=verify-full"
python -m alembic upgrade head --sql
```

Do not use a production URL for offline generation or local tests.

## Legacy data-preserving migration checklist (not for a fresh deployment)

The guarded importer currently supports local, fixed staging, and explicitly
allowlisted Render test destinations; it does not support importing into Neon
production. Do not point the Render test destination variables at production.

### Provisioning and configuration

1. Create a Render PostgreSQL service in the same region as the web service.
   Keep it empty for initial validation; use a separately named disposable
   database for test imports.
2. Copy the PostgreSQL **Internal Database URL** into the web service's
   `DATABASE_URL` secret. Do not paste it into source, command history, reports,
   or chat.
3. Keep `DATABASE_PROVIDER=render`, `DATABASE_SSL_MODE=require`, and
   `REQUIRE_POSTGRES=true` as configured in `render.yaml`. The Render provider
   gate is necessary because the internal endpoint's TLS certificate is
   self-signed; `require` encrypts the connection but does not verify the
   certificate or hostname. Do not use this mode for arbitrary external
   database URLs.
4. Confirm the web service and database use the same region. Verify database
   health and available connection limits in the Render dashboard.
5. Deploy application code only after review/approval. Startup applies
   forward-only Alembic migrations before starting Gunicorn. `database/init_db.py`
   remains a SQLite-only initializer and refuses to initialize when
   `DATABASE_URL` is set.

### Before any data import

1. Pause writes, inventory uploaded files and other non-database state, and
   create an independent, verified SQLite backup and sensitive export.
2. Reconcile the current read-only inventory. The latest verified source
   inventory is **1,349 rows across 26 tables**; earlier reports are stale.
3. Review the export manifest, foreign-key checks, schema, and row-count
   totals. Authentication hashes must be copied unchanged.
4. Run `alembic upgrade head` on a disposable empty Render database and verify
   the expected migration revision and application table schema.
5. For a test import only, set `DATABASE_PROVIDER=render`,
   `DATABASE_SSL_MODE=require`, `MIGRATION_RENDER_TEST_HOST` to the exact host
   of the disposable test database, and
   `MIGRATION_RENDER_TEST_DATABASE_URL` to that database's URL through a secure
   process environment. The database name must be exactly
   `farmer_ai_migration_test`.
6. First run the importer's default dry-run. For a test import, require the
   exact confirmation token
   `render-test:farmer_ai_migration_test`. The importer requires all 26
   application tables to be empty and at Alembic revision
   `0001_initial_schema`; it does not create, truncate, or delete schema/data.
7. Run read-only PostgreSQL validation and require matching table/row counts,
   content hashes, null counts, indexes, key relationships, and Alembic
   revision. Compare critical records and authentication behavior separately.
8. Test registration/login/logout, farmer profiles, crop records, expenses and
   income, updates/deletes, and chatbot interactions against a disposable
   database before considering a production transition.

With the test URL and exact host allowlist supplied through the approved
environment, review the dry run first:

```powershell
python -m migration_tools.postgres_import `
  --export-dir migration_tools\exports\<bundle>
```

Only after explicit approval for that **disposable test database**, the guarded
test import command is:

```powershell
python -m migration_tools.postgres_import `
  --export-dir migration_tools\exports\<bundle> `
  --apply `
  --confirm-destination render-test:farmer_ai_migration_test
```

Afterward, run read-only comparison against the same allowlisted test target:

```powershell
python -m migration_tools.validate_migration `
  --export-dir migration_tools\exports\<bundle> `
  --against-postgres `
  --confirm-destination render-test:farmer_ai_migration_test
```

### Production import and cutover are not authorized

The prepared importer intentionally does **not** accept a production database.
Do not change the test-database guard or point the test variables at production
as a workaround. A production import requires a separate reviewed procedure
and explicit user approval; production cutover requires a second, separate
approval after import verification. Keep the original SQLite file unchanged
and available for rollback until the cutover and retention plan are approved.

At cutover, the operator checklist must additionally include an approved
maintenance window, final write freeze, fresh SQLite and uploaded-file
backups, final export/import, full count/hash/FK comparison, smoke tests,
monitoring, rollback criteria, and explicit approval to route production
traffic to PostgreSQL. Do not claim completion until actual PostgreSQL rows
and application behavior have been verified.

## Current inventory and limitations

The 26 application tables are `users`, `farmer_profiles`,
`crop_recommendations`, `plants`, `disease_scans`, `alerts`,
`irrigation_logs`, `decision_scores`, `password_reset_otps`, `user_sessions`,
`farm_diary_entries`, `farm_expenses`, `farm_income`, `tractor_jobs`,
`tractor_work_events`, `tractor_disputes`, `labour_jobs`, `labour_workers`,
`labour_attendance`, `labour_work_sessions`, `labour_breaks`,
`labour_work_events`, `labour_payments`, `labour_advances`,
`labour_disputes`, and `labour_agreements`.

Chatbot conversation history is client-provided transient context; the current
schema has no chatbot-history table to migrate. Uploaded files are also outside
SQLite and need their own inventory and backup. Partial/expression indexes,
SQLite views/triggers, and foreign-key cycles require manual review if found in
a future source snapshot.

No PostgreSQL migration, data import, deployment, production cutover, or
SQLite source write has been performed. Unit tests cover the PostgreSQL
dialect and guarded Render-test workflow. The live Neon schema should be
validated read-only before any deployment; database-backed write operations
still require testing against an approved disposable PostgreSQL database.
