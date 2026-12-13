# Registered email allotment — revised review

All work is local on `main`. No AWS branch contents were accessed during this
review. No automated tests, SQL execution, production writes, commit, push or
deployment were performed. Verification consists of reviewing `git status` and
`git diff`, static Python syntax parsing, and diff whitespace checking. Runtime
and SQL execution remain unverified.

## Identity boundary

Existing `registrations."Payment ID"` primary keys and `"Merged Into"` links stay
unchanged. Logs, receipts, bulk items, counter references and notification keys
continue to use those internal keys. Public participant inputs use registered
email, normalized with lowercase and trimming. Only allocation member cells use
registered email instead of the internal key.

New Sheets/CSV rows require no Payment ID. Imports first look up the normalized
Email and retain the existing key. A new registration gets a bounded internal
key (`reg_` plus 40 SHA-256 hex characters), with collision checking, to satisfy
the existing VARCHAR(50) primary key without UUIDs or another identity table.
Imports upsert on Email and never update an existing primary key. Blank-email
rows in Sheets are skipped, preserving existing unallocated database records.
Email changes are identity changes and must be reconciled separately.

## Actual application files modified

`git status --short` and `git diff --stat` show eleven tracked application/script
files modified, not just the migration and report:

| File | Purpose |
| --- | --- |
| `app.py` | Resolve participant inputs by email; translate internal group relationships to email allocation cells; retain internal log/counter/receipt keys; handle email manual-room requests; upsert missing display rows. Allocation planning and gender decisions remain unchanged. |
| `allocation_recovery.py` | Normalize new email request fingerprints and resolve the original registration key for new receipt metadata. Existing historical JSON/fingerprints are not rewritten. |
| `sheets_sync.py` | Email-based registration import/matching, allocation validation, Allotted Rooms output, merge-field translation, highlighting and retry output. Internal merge/audit IDs remain unchanged. |
| `registrations_csv.py` | Email-based validation/upserts with preserved existing keys and internal keys for new registrations; retain allotted-headcount protection using email allocation joins. |
| `allocation_emails.py` | Change only the recovery snapshot's member-to-allocation JOIN to Email. SMTP, templates, recipients, queue/event keys and retry/send logic remain unchanged. |
| `allocation_whatsapp.py` | Add Email to the recovery snapshot CTE and change only its allocation JOIN. Delivery behavior and event keys remain unchanged. |
| `disaster_recovery.py` | Validate group occupancy by joining email allocation cells back to internal registrations. |
| `recovery_worker.py` | Compare current registration Sheets state by email and translate registration republish targets back to internal IDs. |
| `templates/index.html` | Email labels/QR input, email scan/recovery payloads, displayed participant emails, and manual-room requests using the leader email. Existing layout/polling remain. |
| `templates/public.html` | Email-only room lookup wording and participant email display. |
| `scripts/disaster_recovery.gs` | Label emergency census participants Registered Email and normalize manual member cells before validation. |

`migrate_registered_email_allotment.sql` and this report are additional untracked
local files, so they do not appear in ordinary `git diff --stat` until added.
Nothing has been staged or committed.

## Complete migration

The complete executable migration is in `migrate_registered_email_allotment.sql`.
It is a one-time migration against the original, unmigrated Supabase schema and
requires the existing runtime/outbox migrations. Do not apply it to a database
where the previous broad draft was executed; that would require separate review.

Its database changes are limited to:

1. Transaction/advisory/table locks; reject non-NORMAL DR state and duplicate
   nonblank normalized emails. Missing or invalid emails are allowed on
   unallocated registrations; allocated slots must resolve to a registration
   with a valid email of at most 150 characters.
2. Temporary snapshots of full registrations, rooms, allocation rows, original
   slot-to-registration-to-email mappings, and per-room occupied counts.
3. Drop only the five single-column allocation-member FKs; widen Mem 1–Mem 5 to
   text. Preserve all registration key types/values and other payment_id columns.
4. Normalize registrations.Email, converting blank emails to NULL. Email remains
   nullable. Add `registrations_email_allocation_unique` and
   `registrations_email_normalized` constraints.
5. Replace each member cell from its captured registration's normalized email,
   preserving every exact slot and room. Empty cells become NULL. Restore the
   five FK names/actions/deferrability, now referencing registrations.Email;
   add `allocations_registered_emails` to reject invalid member emails.
6. Flush deferred constraints/trigger events before DDL and before commit. The
   faulty EXECUTE/IF FOUND check is removed: validation uses direct IF EXISTS.
7. Verify room inventory, registration keys/relationships, allocation row
   identities and non-member fields, each exact slot, and occupied counts.
   Any difference raises an exception and rolls back the transaction.
8. If installed, replace only the forward `dr_census()` projection so new
   emergency sessions reference emails. Existing DR JSON is untouched and the
   function's existing permissions are preserved.
9. Coalesce pending/processing/failed Sheets jobs into one full republish per kind:
   allocations, allotted_rooms, registrations. Replace equivalent legacy Sheets
   retries, clear stale claims, and bump allotments/outbox_seq versions. Original
   internal IDs remain in registration job targets. The allocation push also
   refreshes hostel and registration green highlighting.

No permanent history table is created. Historical receipts/recovery JSON,
notification rows/bodies, logs, app settings, allocation history and bulk item
references are not rewritten. No accommodation notification jobs are inserted;
existing notification deduplication keys remain intact. This migration does not
resend historical emails.

## API formats

Authentication and counter separation remain unchanged. Use registered email in
all participant inputs, URL-encoded when used in paths/query parameters.

- `POST /api/app/lookup`: `{"email":"participant@example.com"}`.
- `POST /api/app/allot`:

```json
{
  "leader": {"email": "leader@example.com"},
  "members": [{"email": "member@example.com"}],
  "note": ""
}
```

Use an empty members array for a single registration.

- `POST /api/scan`: `{"email":"leader@example.com"}`. Keep the existing
  X-Request-ID and counter display_intent mechanism.
- `POST /api/app/merge`:
  `{"leader_email":"leader@example.com","member_email":"member@example.com"}`.
- `GET /api/app/status/<email>`.
- `POST /api/allotments/<leader-email>/rooms`:
  `{"assignments":[{"hostel":"Hostel Name","room":101,"beds":1}],"note":""}`.
  Assignments must match the group's gender counts and room eligibility.
- Recovery: `GET /api/allocation-requests/<request-id>?email=<email>`.
- Park: `POST /api/allocation-requests/<request-id>/park` with
  `{"email":"leader@example.com"}`.
- Retry the original endpoint with the same request ID and equivalent normalized
  email payload only when recovery says safe_retry. Existing committed requests
  can be inspected by status; old Payment ID request fingerprints are untouched.
  Do not replay an old-ID request as a changed email payload under the same ID.
- `POST /api/public/my-room`: `{"email":"participant@example.com"}`; the existing
  query input can also contain the registered email from an existing QR.

Response `payment_id` fields retain their original internal values. Booking and
merged participant objects include email; room member cells and occupant email
fields contain normalized emails. No runtime legacy Payment ID input adapter is
introduced. Existing request UUIDs are retained, not regenerated.

## Google Sheets and rollout order — approval required

1. Back up Supabase and Sheets. Review the SQL against the installed schema.
   Reconcile outstanding desk/Android requests and manual edits. Stop all Render
   writers/workers, bulk jobs, Apps Script monitor/webhooks and human edits;
   ensure DR is NORMAL. Do not allow old/new application versions to overlap.
2. Apply the reviewed SQL in one transaction using a client that stops on error.
   On failure, issue ROLLBACK and resolve the issue while maintenance continues.
3. Keep the Registrations Email column and existing QR Generated values. Remove
   its Payment ID column if desired; it is neither required nor exported. Ensure
   nonblank emails are unique. New rows identify themselves by Email only.
4. Convert Merged Into values in Sheets to leader email and Manual's participant
   column to Email. Convert every occupied Allotments Mem cell to its matching
   email without moving beds/slots. Allotted Rooms' first heading becomes
   Registered Email. No QR regeneration or UI redesign is needed.
5. Deploy the reviewed main code on the existing Render service, retaining
   Supabase connectivity/authentication/email settings. Update Android email
   payloads and the installed emergency Apps Script reference heading.
6. While incoming edits/allotments remain paused, run the controlled existing
   output sync/drain the coalesced jobs. Converted Sheets must agree with the DB
   before bidirectional pulls resume. Existing conflict protections can reject
   old-ID Sheets; do not bypass them. Refresh live DR baselines through the
   normal verified sync, not through historical JSON rewriting.
7. Manually verify email lookup/QR, single/group/manual allocation, retries,
   highlighting and all counters (including a missing display row). Reopen only
   after those checks are approved. No such runtime checks were performed here.

Database and Sheets changes are not a shared transaction. Keep maintenance active
until both agree; a rollback before reopening restores both backups and the old
application together.
