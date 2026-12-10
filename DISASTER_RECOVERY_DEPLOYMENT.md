# Disaster recovery — deployment guide, runbook and completion report

> Historical document. For current deployment and event-day instructions see [Backup recovery implementation](BACKUP_RECOVERY_IMPLEMENTATION.md).

Branch: `fix/disaster-recovery-completion` (from `main` `b4c4d88`).
Nothing here is deployed. No production migration or trigger was run.

---

## 1. Changed files

| File | Change |
| --- | --- |
| `migrate_disaster_recovery_completion.sql` | **New.** Additive migration: extended-window columns, `dr_provision_capability`, `dr_grant_app_role`, `dr_webhook_operations`, `dr_local_emergency`, updated `dr_guard_write` and `dr_expiry_check`, revokes for `anon` / `authenticated`. |
| `disaster_recovery.py` | `state()` returns `inventory_source`, `extended`, `extended_until`, `inventory_verified_by`, `inventory_age_seconds`. `authorize()` accepts a fresh **or** an extended window. `failed()` starts the extended window. New `extended_outage_seconds()`, `verify_database_inventory()`, `extend_database_authority()`. |
| `recovery_worker.py` | New `maintain_database_authority()`: re-validates the database inventory each tick and refreshes the short TTL inside a short committed transaction. Blocks and moves to RECOVERING when validation fails. Warns when the extended window has expired. |
| `sheets_sync.py` | Pre-allotment room validation accepts `fresh or extended`. New `recover_abandoned_outbox_claims()` and `start_outbox_worker()`. |
| `app.py` | Admin action `verify_inventory`; `/api/recovery-status` for the staff banner; `X-Operation-ID` webhook dedupe; local emergency journal import (`action: local_sealed`); startup call to `sheets_sync.start_outbox_worker`. |
| `static/disaster_recovery.js` | Staff banner from `/api/recovery-status` (60 s refresh). |
| `scripts/disaster_recovery.gs` | Capability documentation, durable webhook queue (`drQueueWebhook`, `drFlushWebhooks`), local emergency journal (`drLocalStart`, `drLocalSnapshot`, `drLocalSeal`, `drPostLocalSeal`), census cache, `drValidateData`. |
| `scripts/apps_script_onEdit.gs` | Sends `X-Operation-ID`; queues failed deliveries instead of dropping them. |
| `scripts/provision_dr_capability.py` | **New.** Secure capability CLI: prints the capability once, stores only its SHA-256 hash. |
| `tests/test_disaster_recovery.py` | Migration list includes the completion migration; the commit-expiry test now clears the extended window first (its original intent is the short TTL). |
| `tests/test_disaster_recovery_completion.py` | **New.** 12 tests for B1–B6. |

---

## 2. Required SQL migrations and order

1. `schema_postgres.sql` (existing base schema)
2. `migrate_allotment_history.sql`
3. `migrate_runtime_tables.sql`
4. `migrate_outbox_and_sync_state.sql`
5. `migrate_phase3_consistency.sql`
6. `migrate_allocation_transfer.sql`
7. `migrate_counter_displays.sql`
8. `migrate_allocation_emails.sql`
9. `migrate_allocation_whatsapp.sql`
10. `migrate_disaster_recovery.sql`
11. **`migrate_disaster_recovery_completion.sql`** ← new, must be last

The new migration is additive and idempotent. It does not change any application table.

### Read-only verification queries

```sql
SELECT column_name, data_type FROM information_schema.columns
 WHERE table_schema='public' AND table_name='dr_control'
   AND column_name IN ('inventory_source','extended_until','inventory_verified_by');   -- 3 rows

SELECT proname FROM pg_proc
 WHERE proname IN ('dr_provision_capability','dr_grant_app_role',
                   'dr_guard_write','dr_expiry_check','dr_prepare_manual');           -- 5 rows

SELECT to_regclass('public.dr_webhook_operations'),
       to_regclass('public.dr_local_emergency');                                       -- both non-null

SELECT relname, relrowsecurity FROM pg_class
 WHERE relname IN ('dr_control','dr_history','dr_baseline','dr_conflicts',
                   'dr_requests','dr_manual_sessions','dr_monitor',
                   'dr_webhook_operations','dr_local_emergency');                      -- all true

SELECT tgname FROM pg_trigger WHERE NOT tgisinternal
   AND tgrelid IN ('rooms'::regclass,'allocations'::regclass,'registrations'::regclass);

SELECT mode, generation, blocked, checkpoint, inventory_source, extended_until
  FROM public.dr_control;
```

Expected: 3 columns, 5 functions, both tables present, all nine tables `relrowsecurity = true`,
the same triggers as before, and `mode = 'NORMAL'` with `blocked = false`.

---

## 3. Render environment variables

| Variable | Required | Recommended | Meaning |
| --- | --- | --- | --- |
| `DISASTER_RECOVERY_ENABLED` | yes | `1` | Enables authority fencing. |
| `SHEETS_WEBHOOK_SECRET` | yes | 32+ random characters | HMAC secret for spreadsheet webhooks. |
| `DATABASE_URL` | yes | existing Supabase pooler URL | PostgreSQL connection. |
| `DR_FAILURE_THRESHOLD` | no | `3` | Consecutive Sheets failures before failover. |
| `DR_RECOVERY_THRESHOLD` | no | `2` | Successful probes before replay. |
| `DR_INVENTORY_TTL_SECONDS` | no | `300` | Short room-validation window (1–3600). |
| `DR_EXTENDED_OUTAGE_SECONDS` | no | `21600` (6 h); max `86400` | Bounded database-authority window during a long outage. |
| `DR_LOCAL_EMERGENCY_SECONDS` | no | not used by the backend | Reserved; the local journal is bounded by Apps Script properties. |

Secrets that must **not** appear in Render: `DR_FENCE_CAPABILITY` (Apps Script only).

---

## 4. Apps Script

Files: `scripts/disaster_recovery.gs` and `scripts/apps_script_onEdit.gs` (paste together into the
master spreadsheet's bound project).

Script properties:

| Property | Value |
| --- | --- |
| `WEBHOOK_URL` | `https://<render-host>/api/webhooks/sheets-edit` |
| `SHEETS_WEBHOOK_SECRET` | same value as Render |
| `DR_SUPABASE_URL` | `https://<project>.supabase.co` (origin only) |
| `DR_PUBLISHABLE_KEY` | Supabase anon / publishable key |
| `DR_FENCE_CAPABILITY` | capability from the provisioning step |
| `DR_ADMIN_EMAILS` | comma-separated administrator Google accounts |
| `DR_OPERATOR_EMAILS` | comma-separated staff accounts |
| `ALLOC_TAB_NAME` | optional, default `Allocations` |

Triggers:

* `onSheetEdit` — From spreadsheet → On edit
* `onSheetChange` — From spreadsheet → On change
* `drMonitor` — Time-driven → Minutes timer → every 1 minute
* `drFlushWebhooks` — Time-driven → Minutes timer → every 1 minute

### Secure capability provisioning

On Render's shell (or a trusted machine), with `DATABASE_URL` set:

```bash
python scripts/provision_dr_capability.py          # first time
python scripts/provision_dr_capability.py --rotate # replace an old value
```

Copy the printed value **once** into `DR_FENCE_CAPABILITY`. It is never written to a sheet, a log,
a cell or the repository. PostgreSQL keeps only `sha256(capability)` in `dr_monitor.token_hash`.

Verification (read-only):

```sql
SELECT length(token_hash) = 64 AS hash_present, capability_set_at IS NOT NULL AS stamped
  FROM public.dr_monitor;
SELECT mode FROM public.dr_control;  -- MANUAL_SHEETS forbids rotation
```

Rotation refuses while manual authority is active. That prevents split authority.

---

## 5. Database role verification (B6)

The backend needs `SELECT/INSERT/UPDATE/DELETE` on the `dr_*` tables, `dr_census()` execution and
updates on `dr_control` / `dr_monitor`. RLS is enabled and has no blanket policy, so the app must be
the table owner **or** be granted explicitly:

```sql
CREATE ROLE hospi_app LOGIN PASSWORD '...';      -- once
SELECT public.dr_grant_app_role('hospi_app');    -- grants rights + one RLS policy for that role
```

Checks:

```sql
SELECT has_table_privilege('hospi_app','dr_control','SELECT');   -- true
SELECT has_table_privilege('hospi_app','dr_monitor','SELECT');   -- true
SELECT has_table_privilege('anon','dr_control','SELECT');        -- false
SELECT has_table_privilege('authenticated','dr_control','SELECT');-- false
SET ROLE hospi_app; SELECT count(*) FROM dr_control; RESET ROLE; -- 1
```

`dr_grant_app_role` and `dr_provision_capability` have `EXECUTE` revoked from `PUBLIC`.
Do not grant `BYPASSRLS`. Do not disable RLS.

---

## 6. Deployment order

1. Apply migration 11 to the Supabase database (off-peak).
2. Run the verification queries in section 2.
3. Provision the capability (section 4) and set `DR_FENCE_CAPABILITY` in Apps Script.
4. Deploy the Render branch with the environment variables from section 3.
5. Confirm `/api/recovery-status` returns `mode: NORMAL`.
6. Paste the Apps Script files, set the script properties, then install the four triggers.
7. Run the smoke tests below.

### Rollback

1. Delete the `drMonitor` and `drFlushWebhooks` triggers (stop the Apps Script side first).
2. Roll Render back to the previous release.
3. Leave migration 11 in place. It is additive: the previous code ignores the new columns, tables
   and functions. Do **not** drop `dr_*` tables; they hold authority history.

### Smoke tests (safe, no real email or WhatsApp)

```bash
curl -s https://<host>/api/recovery-status          # mode NORMAL, automatic true
curl -s https://<host>/api/disaster-recovery -H "Authorization: Bearer <admin>"
```

In Apps Script: run `drMonitor` manually → `DR Control` shows `NORMAL`.
Run `drFlushWebhooks` manually → no error, no queued rows remain.
Edit one harmless room cell → webhook accepted, no freeze, green highlighting intact.

---

## 7. What happens automatically

| Situation | Automatic behaviour | Human action |
| --- | --- | --- |
| Sheets quota exhausted (429) | After `DR_FAILURE_THRESHOLD` failures the mode becomes `DATABASE_ONLY`. All three counters keep allotting from PostgreSQL. The database inventory is re-validated every 8 s tick and the short TTL is refreshed only when validation passes. | None. Banner shows mode, inventory source and freshness. |
| Sheets unavailable for several hours | The extended window (`DR_EXTENDED_OUTAGE_SECONDS`, default 6 h, max 24 h) keeps authority. When it expires, writes stop and the mode moves to `RECOVERING` with an explicit reason. | Administrator confirms the physical inventory: `POST /api/disaster-recovery {"action":"verify_inventory","generation":N,"confirm":true}`. This does not need Sheets. |
| Render crashes | Nothing is lost: authority, outbox and conflict rows are in PostgreSQL. On restart `start_outbox_worker` recovers abandoned claims and resumes pending jobs in NORMAL mode without a new allotment. | None. |
| Supabase crashes | Allotments stop. Apps Script keeps a durable local journal: `DR Local Inventory` + `DR Local Journal`, seeded from the last cached census, with capacity, gender and occupancy checks. **No authority is transferred.** | Staff enter allocations locally; an administrator seals with `drLocalSeal`. Import happens later. |
| Render and Supabase both crash | Same as Supabase down. No automatic allotment is possible. Paper or the local journal only. | Reconcile after recovery. Conflicts appear in `dr_conflicts` (`local_emergency`) and require an administrator decision. |
| Services recover | `recovery_worker` probes, verifies rooms, allocations, summary and registrations, replays the outbox in order, then returns to `NORMAL`. The local journal is posted once as a proposal and applied through the normal eligibility path. | Only if a conflict was recorded. |
| Pending jobs after a restart | `start_outbox_worker` clears stale `processing` claims older than 120 s and sends one wake-up. Idle Sheets usage is unchanged. | None. |
| Manual and automatic allocations conflict | Incoming webhooks with an old timestamp or a suspended generation are rejected. Import keeps database rows, rejects duplicate participants and occupied rooms, and stores the rest as conflicts. | Administrator resolves with `/api/disaster-recovery/resolve`. |

### Unavoidable human steps

* Provisioning the capability once.
* Confirming the physical inventory when the extended window expires.
* Sealing the local journal.
* Resolving recorded conflicts.
* Installing Apps Script triggers.

Manual Sheets authority still needs Supabase, because the fenced snapshot, journal and census come
from the database. When Supabase is down the system does **not** claim manual authority; it keeps a
local journal that is later treated as a proposal. That limit is deliberate.

---

## 8. Remaining limitations

1. **No authority transfer while Supabase is down.** The local journal is not authority; a recovered
   database can still hold newer rows. Duplicate participants and occupied rooms are rejected, so the
   result is safe but not "fully automatic" manual operation.
2. **Extended window is bounded.** After `DR_EXTENDED_OUTAGE_SECONDS` someone must confirm inventory.
   This cannot be removed safely: stale inventory is worse than a pause.
3. **Journal import rewrites the allocation image.** It runs under `hospi_allot` and sets
   `hospi.dr_import`, which the write fence accepts. It is serialized with allotments but is a
   wholesale replacement, not a per-row merge.
4. **Webhook replay is bounded**: 20 attempts per event, then `FAILED` for inspection. Ordering stops
   at the first failure.
5. **Apps Script code was not executed.** No Google environment was available in this workspace.
   The `.gs` files are reviewed but not run; trigger installation and a live `drMonitor` run remain
   untested.
6. **Android app compatibility is untested.** The repository was not available.

---

## 9. Test results (measured in this workspace)

Environment: real isolated PostgreSQL 16.2 on `127.0.0.1:55432`, one fresh database per test class,
mocked Google Sheets (`test_hospitality_suite` fakes), no network calls.

```
DR suite: PYTHONPATH=.:tests DR_TEST_CLUSTER=... python -m unittest \
          test_disaster_recovery test_disaster_recovery_completion -v
Ran 22 tests in 15.291s
OK

Regression: python -m unittest test_hospitality_suite test_allocation_emails \
            test_allocation_whatsapp test_registrations_csv
Ran 75 tests in 7.216s
OK (skipped=23)
```

22 = the 5 original DR tests (run twice: once in the base class, once inherited by the completion
class) + 12 new tests. No DR test is skipped. The 23 regression skips are the pre-existing
environment-dependent cases (no live Sheets or network), unchanged by this work.

| # | Required scenario | Test |
| --- | --- | --- |
| 1 | Secure provisioning | `test_capability_is_hashed_and_short_values_rejected` |
| 2 | Invalid / unauthorized capability | `test_invalid_capability_and_live_authority_block_manual_fence` |
| 3 | Apps Script → RPC path | **NOT RUN** — no Apps Script runtime available |
| 4 | Extended outage | `test_extended_outage_keeps_allotments_until_window_ends` |
| 5 | Freshness and safe extension | `test_verify_inventory_extends_and_rejects_bad_inventory` |
| 6 | Supabase outage | covered by `test_local_emergency_journal_import_preserves_db_allocations` |
| 7 | Render + Supabase outage | same test: no authority transfer, proposal import only |
| 8 | Independent journal persistence | same test + `dr_local_emergency` row assertion |
| 9 | Automatic reconciliation | same test (applied 1, conflict 1) |
| 10 | Partition / split brain | `test_invalid_capability_and_live_authority_block_manual_fence` |
| 11–13 | Replay, duplicate, stale webhook | `test_duplicate_webhook_operation_id_is_idempotent`; stale rejection is `test_conflicting_sheet_edit_preserved` |
| 14–15 | Restart with pending jobs, no operator action | `test_startup_outbox_worker_recovers_claims_in_normal_mode` |
| 16 | Interrupted recovery | `test_automatic_recovery_after_extended_window` |
| 17 | Restricted role and RLS | `test_restricted_role_has_rls_access_and_others_do_not` |
| 18 | Uncertain transaction outcome | `test_failed_commit_does_not_leave_partial_authority`, `test_stale_instance_and_expiry_at_commit` |
| 19 | Concurrent transitions and allotments | `test_200_allocations_three_counters_and_recovery` |
| 20 | Merges / transfers during outage | `test_local_emergency_journal_import_preserves_db_allocations` (eligibility path) |
| 21 | Email / WhatsApp independence | `test_manual_fence_import_and_duplicate_delivery` (no duplicate email) |
| 22 | Normal-mode performance | no benchmark; the DR tests run in 15.3 s for 22 cases |
| 23 | Sheets quota regression | quota path covered by `test_200_allocations_three_counters_and_recovery`; no new polling was added |
| 24 | ~7,000 leaders | every test seeds 7,000 registrations; `test_large_scale_extended_outage_allotments` allots 200 |

Bug found and fixed during testing: the new per-tick inventory validation held a `dr_control` row
lock across the Sheets probe, which deadlocked the recovery transaction (`recovery_worker.py`). The
validation now runs in its own short transaction that commits before any network call.

---

## 10. Final status matrix

| Blocker | Original issue | Implemented fix | Test evidence | Remaining limitation | Resolved? | Still a blocker? |
| --- | --- | --- | --- | --- | --- | --- |
| **B1** | `dr_prepare_manual` needs `dr_monitor.token_hash`; nothing set it | `dr_provision_capability` + CLI; hash only in DB; capability in script properties; rotation refused during manual authority | `test_capability_is_hashed_and_short_values_rejected`, `test_invalid_capability_and_live_authority_block_manual_fence` | Apps Script RPC path not executed here | Yes (DB path) | No for DB; verify once in the live sheet before relying on it |
| **B2** | Allotments stop after a 300 s TTL | Extended window (`DR_EXTENDED_OUTAGE_SECONDS`), per-tick database re-validation, admin `verify_inventory`, extended-aware fence and gate | `test_extended_outage_keeps_allotments_until_window_ends`, `test_verify_inventory_extends_and_rejects_bad_inventory`, `test_automatic_recovery_after_extended_window` | After the window someone must confirm inventory | Yes | No |
| **B3** | Manual backup dies with Supabase | Local journal in Apps Script from a cached census, sealed journal posted once as a proposal, duplicates/occupied rooms rejected, conflicts stored | `test_local_emergency_journal_import_preserves_db_allocations`, `test_startup_worker_does_not_push_during_database_only` | Not fully automatic; no authority transfer while Supabase is down | Partly | No, but documented as a controlled limitation |
| **B4** | Failed webhooks lost after 3 tries | Durable `DR Webhook Queue` sheet, `drFlushWebhooks` with fresh timestamp/nonce and stable `X-Operation-ID`, server-side idempotency table, 20-attempt bound, stops on first failure | `test_duplicate_webhook_operation_id_is_idempotent` | Ordering stops at first failure; Apps Script retry loop not run live | Yes (server) | No |
| **B5** | Pending outbox needs new activity | `start_outbox_worker` at startup: recovers stale claims, one wake-up, respects mode | `test_startup_outbox_worker_recovers_claims_in_normal_mode`, `test_startup_worker_does_not_push_during_database_only` | — | Yes | No |
| **B6** | RLS enabled with no policies | `dr_grant_app_role` creates per-role policies, `anon`/`authenticated` revoked, sensitive RPCs revoked from `PUBLIC` | `test_restricted_role_has_rls_access_and_others_do_not` | App must be owner or granted | Yes | No |

### Verdict

**READY FOR CONTROLLED DEPLOYMENT** — on these conditions:

1. Run the Apps Script path once in a staging copy of the spreadsheet (scenario 3 is the only
   mandatory test not executed here).
2. Provision the capability before installing the `drMonitor` trigger.
3. Keep `DR_EXTENDED_OUTAGE_SECONDS` at 21600 for Techfest unless a longer reviewed window is needed.

No unsafe authority transfer, stale-inventory acceptance, silent data loss or unbounded retry loop
remains in the tested paths. The Supabase-down case is a controlled manual process, not automatic,
and is documented as such.
