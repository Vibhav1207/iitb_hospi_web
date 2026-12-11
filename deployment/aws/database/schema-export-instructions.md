# Source inspection and export — NOT executed

Install PostgreSQL `psql`, `pg_dump`, `pg_restore` on Windows PATH. Match the source major version or use compatible newer clients; target must support the source schema. Inspect before choosing Ubuntu packages. Never place passwords or database URLs on command lines or in tracked files.

Privately configure `%APPDATA%\postgresql\.pg_service.conf` and `pgpass.conf` with an editor. Restrict ACLs to your account. Use direct/session source connectivity, not transaction pooling. Example service structure:

```ini
[source]
host=SOURCE_HOST
port=SOURCE_PORT
dbname=SOURCE_DATABASE
user=SOURCE_EXPORT_ROLE
sslmode=verify-full
sslrootcert=C:/private/source-ca.crt
[target]
host=127.0.0.1
port=5432
dbname=hospi
user=hospi_app
```

pgpass format: `host:port:database:username:password`; escape colons/backslashes. Never echo these files. Export role must read complete RLS-protected data; do not silently export a policy-filtered subset. Do not export password hashes with pg_dumpall.

Only after separate source-access approval, Windows CMD from repository root:

```cmd
psql --version
pg_dump --version
psql "service=source" -X -v ON_ERROR_STOP=1 -c "SHOW server_version;"
psql "service=source" -X -v ON_ERROR_STOP=1 -f deployment\aws\database\inspect.sql -o C:\private\source-catalog.txt
```

Review application-owned schemas/dependencies. `public` is a candidate, not a verified complete scope. Exclude Supabase auth/storage/realtime/platform schemas; inspect functions referring to them. Obtain deployed `sheet_sync_queue` definition if present; do not synthesize it.

After confirming approved objects are in public:

```cmd
pg_dump "service=source" -Fc --schema=public --no-owner --no-acl --file=C:\private\hospi-consistent.dump
pg_restore --list C:\private\hospi-consistent.dump > C:\private\hospi-archive.list
pg_restore --schema-only --no-owner --no-acl --file=C:\private\hospi-schema.sql C:\private\hospi-consistent.dump
pg_restore --data-only --no-owner --no-acl --file=C:\private\hospi-data.sql C:\private\hospi-consistent.dump
certutil -hashfile C:\private\hospi-consistent.dump SHA256
```

One archive supplies schema and data from one consistent snapshot. Separate exports below are appropriate only with writers paused or the SAME exported snapshot:

```cmd
pg_dump "service=source" --schema=public --schema-only --no-owner --no-acl --file=C:\private\schema-only.sql
pg_dump "service=source" --schema=public --data-only --no-owner --no-acl --file=C:\private\data-only.sql
```

Online paired exports: session A runs `BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT pg_export_snapshot();` and stays open. Pass `--snapshot=SNAPSHOT_ID` to BOTH pg_dump commands; commit A after completion. Final cutover still pauses all writers.

Review RLS role references, function bodies/security-definer owners, extensions and dependencies in protected schema output. `--no-acl` does not remove role names in policies/functions. Prepare a reviewed TOC/portable schema derivative, retaining original archive/checksum. Never restore platform schemas or create dummy Supabase roles just to suppress errors.

References: [pg_dump](https://www.postgresql.org/docs/current/app-pgdump.html), [pg_restore](https://www.postgresql.org/docs/current/app-pgrestore.html).
