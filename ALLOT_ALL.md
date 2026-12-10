# Allot All

Allot All is disabled unless `BULK_ALLOT_ENABLED=true`. It runs inside the
existing Render web process and uses one daemon thread with one transaction per
group. Existing allocations are checked before every write; the normal
advisory allocation lock is retained.

Apply `migrate_bulk_allot.sql` manually in Supabase SQL Editor only after
review. The migration is additive and idempotent. No application startup DDL is
performed.

Render settings:

```text
BULK_ALLOT_ENABLED=true
ALLOCATION_EMAIL_PROVIDER=disabled
ALLOCATION_EMAIL_WORKER=disabled
WHATSAPP_ENABLED=false
```

The administrator opens Registrations, clicks **Allot All**, selects
`standard` or `simple`, and confirms the administrator password. Notifications
are deferred by default. After reviewing the completed job, use the release
control endpoint to enqueue WhatsApp notices.

Read-only schema checks:

```sql
SELECT table_name
FROM information_schema.tables
WHERE table_schema='public'
  AND table_name IN ('bulk_allot_jobs','bulk_allot_items')
ORDER BY table_name;

SELECT column_name, data_type, is_nullable
FROM information_schema.columns
WHERE table_schema='public'
  AND table_name IN ('bulk_allot_jobs','bulk_allot_items')
ORDER BY table_name, ordinal_position;

SELECT indexname, indexdef
FROM pg_indexes
WHERE schemaname='public' AND indexname LIKE 'bulk_allot%';
```

If the process restarts, a queued or running job remains durable. Start the
application with `BULK_ALLOT_ENABLED=true` to resume processing. A paused job
must be resumed by an administrator. Cancellation preserves already committed
allocations and leaves remaining items pending.
