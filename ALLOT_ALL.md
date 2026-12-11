# Allot All

Allot All is disabled unless `BULK_ALLOT_ENABLED=true`. It reads the existing
`Manual` worksheet in worksheet order, resolves each Payment ID against the
authoritative database, skips already allotted groups, and uses one daemon
worker with one transaction per group. Existing allocations are checked again
before every write; the normal advisory allocation lock is retained.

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

The administrator opens Registrations, clicks **Allot All**, reviews the Manual
worksheet preview (total rows, already allotted, eligible bookings, and male /
female bed requirements), and confirms the administrator password. The
canonical `plan_gender` allocation engine is always used. Notifications are
deferred by default. After reviewing the completed job, use the release control
endpoint to enqueue WhatsApp notices.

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

If the process restarts, a queued or running job remains durable. A status read
restarts the worker for an unfinished job when `BULK_ALLOT_ENABLED=true`. A
paused job must be resumed by an administrator. Systemic errors pause the job
with the current item pending; definitive capacity and invalid-booking failures
are recorded per item and processing continues. Stop/cancellation preserves
already committed allocations and leaves remaining items pending.
