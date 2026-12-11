# Restore — stopped workers, new target only

Never run on production during preparation. Stop web and notification workers. Never run allocation resets, legacy SQL Server scripts or destructive `schema_postgres.sql`.

## Preferred: inspected consistent archive

Create target with setup-postgresql.sh. Inspect archive hash, TOC, policies, extensions and dependencies. Prepare reviewed.list excluding/replacing incompatible platform objects. Policies can reference missing Supabase roles even with no-acl. A reviewed portable derivative may be required; the unmodified archive is not guaranteed portable.

Restore pre-data, data, post-data so normal/deferred DR triggers are installed AFTER copied data. Verify trigger placement in TOC. Stop on any error. No --clean/--disable-triggers shortcuts.

```bash
sudo systemctl stop hospitality-web hospitality-email hospitality-whatsapp
sudo -u postgres pg_restore --exit-on-error --no-owner --no-acl --role=hospi_owner --dbname=hospi --section=pre-data --use-list=/private/reviewed.list /private/hospi-consistent.dump
sudo -u postgres pg_restore --exit-on-error --no-owner --no-acl --role=hospi_owner --dbname=hospi --section=data --use-list=/private/reviewed.list /private/hospi-consistent.dump
sudo -u postgres pg_restore --exit-on-error --no-owner --no-acl --role=hospi_owner --dbname=hospi --section=post-data --use-list=/private/reviewed.list /private/hospi-consistent.dump
sudo -u postgres psql -X -d hospi -v ON_ERROR_STOP=1 -f /opt/hospitality/app/deployment/aws/database/grants.sql
```

Use a private postgres-readable archive directory. Add missing repository migrations only after catalog comparison. Windows CMD equivalents use a privately configured target_owner service with sufficient restore privileges:

```cmd
pg_restore --exit-on-error --no-owner --no-acl --section=pre-data --dbname="service=target_owner" --use-list=C:\private\reviewed.list C:\private\hospi-consistent.dump
pg_restore --exit-on-error --no-owner --no-acl --section=data --dbname="service=target_owner" --use-list=C:\private\reviewed.list C:\private\hospi-consistent.dump
pg_restore --exit-on-error --no-owner --no-acl --section=post-data --dbname="service=target_owner" --use-list=C:\private\reviewed.list C:\private\hospi-consistent.dump
psql "service=target_owner" -X -v ON_ERROR_STOP=1 -f deployment\aws\database\grants.sql
```

## Empty synthetic staging baseline ONLY

core-schema.sql is existing core DDL without drops/fixtures. initialize.sql orders checked-in migrations. bulk-portable.sql only replaces unconditional Supabase-role revokes with PUBLIC. This is NOT a verified production schema; sheet_sync_queue is deliberately not invented.

```bash
cd /opt/hospitality/app
sudo -u postgres psql -X -d hospi -v ON_ERROR_STOP=1 -c 'SET ROLE hospi_owner' -f deployment/aws/database/initialize.sql
sudo -u postgres psql -X -d hospi -v ON_ERROR_STOP=1 -f deployment/aws/database/grants.sql
```

Do not initialize a restored database: migration seed rows conflict with imported singleton/display data. Baseline refuses existing core tables. No fixture insertion is included.

## Validation

```cmd
psql "service=source" -X -v ON_ERROR_STOP=1 -f deployment\aws\database\validation.sql -o C:\private\source-validation.txt
psql "service=target" -X -v ON_ERROR_STOP=1 -f deployment\aws\database\validation.sql -o C:\private\target-validation.txt
fc C:\private\source-validation.txt C:\private\target-validation.txt
```

Compare catalogs, counts, occupancy, orphan checks and sequence last_value/is_called. Next generated IDs must exceed maxima; do not call nextval just to inspect. Repeated member IDs are legitimate group occupants. Investigate mismatches and verify gender/merged-group counts in synthetic acceptance tests.

DR triggers remain: dr_guard permits NORMAL writes; dr_expiry fences DATABASE_ONLY expiry; dr_inventory_change invalidates freshness. DR=0 does NOT override restored DB authority. AWS startup refuses non-NORMAL state. Reconcile source manual authority BEFORE final snapshot; never blindly reset mode/drop triggers. Target hospi_app/PUBLIC cannot execute dr_prepare_manual. Preserve functions for later reintroduction.

Runtime role has CRUD/sequence grants, no superuser/BYPASSRLS/schema-create or ownership. Explicit backend policies permit RLS access. Inspect restrictive exported policies that may still deny access. Test effective role operations with synthetic data; grants alone are not proof.
