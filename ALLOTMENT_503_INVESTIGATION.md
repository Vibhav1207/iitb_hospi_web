# Allotment 503 — narrowed fix using supplied PID evidence

Local changes only on main (Render + Supabase). No AWS branch access, production
connection/data change, SQL execution, automated tests, commit, push or deployment.

## Established failure path

The exact response, `Allocation data is busy. Check request status before
retrying.`, is returned by `_scan_existing_display()` in app.py. That function
uses the existing 500ms PostgreSQL lock_timeout and tries to acquire the
transaction-scoped hospi_allot lock before doing the email lookup. The observed
lock holder explains that failure. This response occurs before room validation
and before any new bed allocation by this scan.

Supplied evidence:

| PID | Evidence | Interpretation |
| --- | --- | --- |
| 1025300 | Idle in transaction, ClientRead, last query pg_try_advisory_lock(hashtext('hospi_sheets_sync')), holds 846854830, age 19m22s | The sync owner is retaining its Sheets mutex while the job runs on its separate import connection. |
| 1025301 | Active, ClientRead, last query SELECT Payment ID FROM registrations WHERE Email=$1, holds hospi_allot (1122521024), age 19m17s | The import is stuck in the new per-email key-resolution path while still owning the global allocation transaction. |

The code matches that two-connection pattern exactly: `_run_pull_once()` acquires
its Sheets mutex connection, then `_do_pull()` opens the import connection.
`sync_all_from_sheet()` fetches Google Sheets before acquiring hospi_allot, then
runs registration import inside an explicit Psycopg pipeline. Each registration
and merge leader calls `registration_key_for_email(cur, email)`, executing and
fetching one or two queries. The helper uses that SAME cursor/connection; it does
not create another transaction or database connection.

The helper introduced O(registrations + merges) dependent database exchanges
under the global lock. Fetches in an explicit pipeline flush results without
necessarily issuing a protocol Sync. ClientRead means PostgreSQL is waiting for
client/protocol input, not executing an expensive lookup or waiting for a
PostgreSQL row/advisory blocker. The evidence strongly localizes the stall to
this dependent pipeline/proxy exchange. It does not prove a particular Supavisor
version defect or transaction-pooling configuration, and query count alone does
not explain a 19-minute ClientRead wait.

The transaction stays open because this read has not returned and the import has
not reached its final commit. `_do_pull()` and the Sheets mutex both have finally
cleanup, but that cleanup cannot run while the import remains stuck. This is
not an email helper that opens and forgets to close its own connection.

No Google Sheets call or new database connection occurs inside the audited
post-lock import section. Internal Payment ID lookup is necessary to preserve
existing registration and merge keys; it is not a stale allocation-cell lookup.
The supplied six allocation rows, 17 beds and zero invalid references also give
no evidence of a broken allocation FK.

## Smallest retained patch

Only two application files differ from main's HEAD:

- registrations_csv.py: add `registration_keys_for_emails(cur, emails)`. It resolves
  all requested normalized emails with one SELECT, plus at most one collision
  check for generated keys belonging to genuinely new registrations. Existing
  registration IDs, new-key format, and collision protection remain unchanged.
  Existing single-row webhook and CSV import code remains unchanged.
- sheets_sync.py: call that batch helper once for the complete registration/merge
  snapshot. Replace per-row database calls with dictionary reads. Replace the
  outer `conn.pipeline()` with `conn.transaction()` so dependent reads use normal
  request/response exchanges. Independent executemany writes retain their
  driver's normal batching.

The connection already has an outer transaction that owns hospi_allot, so the
inner transaction context is a savepoint, not another connection or an early
commit. The global lock stays held across validation/import writes until the
existing final commit (or outer rollback on failure). All snapshot/version,
merge, outbox and allocation protections remain in place.

The earlier speculative changes to recovery configuration, Sheets mutex
lifetime, transaction error logging, and validation lock timeout have been
removed from the local patch. app.py and allocation_recovery.py now match HEAD.
There are no changed timeout values, removed advisory locks, bypassed validation,
recovery alterations, schema/migration changes, notification changes or UI changes.

## What FAILED and the duration mean

Recovery finalization marks the matching PROCESSING generation FAILED when the
handler returns without an atomic COMMITTED receipt. This busy response can
therefore end as FAILED even though this scan never allocated beds. It does not
establish an email/FK failure. The busy response's allocation-lock wait itself
is limited to 500ms; the reported approximately 270 seconds is not an intentional
scan timeout and needs request/coordinator/poll timestamps to attribute exactly.

## Runtime checks remaining after approval

1. Verify the actual DATABASE_URL and RECOVERY_DATABASE_URL modes. Supavisor
   transaction mode does not preserve session-level lock ownership across
   transactions. Existing recovery session locks require a direct/session-mode
   endpoint to the SAME database, as NETWORK_RECOVERY.md already documents.
   This remains a separate configuration check, not a confirmed cause of this
   particular response. No URI or configuration was changed.
2. Reconcile the existing stalled job/requests before restarting old workers.
   Local code cannot release locks owned by old deployed processes. No sessions
   were terminated and no receipt states were cleared. Recovery must govern any
   retry; do not infer safe retry solely from elapsed time.
3. Manually run a representative Sheets pull through the deployed Supavisor
   endpoint after the approved rollout. Verify the per-row SELECT loop is gone,
   the import commits promptly, and both lock lifetimes end with job completion.
4. Verify concurrent email scans, same-request-ID recovery, normalized email cells,
   preserved internal keys/merges, room validation, counters, and Sheets sync.
   Check the global lock still serializes allocations and no beds are duplicated.
5. If ClientRead stalls persist with the explicit pipeline removed, capture the
   driver thread stack and Supavisor/version/network diagnostics at the same time
   as pg_stat_activity; that would establish the remaining transport cause.

Validation performed locally: static Python syntax parsing and git diff --check.
No application module was imported and no automated tests or live requests ran.

Protocol references:

- [Psycopg pipeline synchronization](https://www.psycopg.org/psycopg3/docs/advanced/pipeline.html)
- [PostgreSQL wait events](https://www.postgresql.org/docs/current/monitoring-stats.html)
- [Supavisor pool modes](https://supabase.com/kb/troubleshooting/supavisor-and-connection-terminology-explained-9pr_ZO)
