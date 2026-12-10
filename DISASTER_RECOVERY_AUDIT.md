# Disaster Recovery Audit — iitb_hospi_web

> Historical document. For current deployment and event-day instructions see [Backup recovery implementation](BACKUP_RECOVERY_IMPLEMENTATION.md).

Audit date: 2026-12-09
Audited source: GitHub `Vibhav1207/iitb_hospi_web`, branch `main` at `b4c4d88`
Auditor environment: isolated Linux VM, PostgreSQL 16.2 (temporary cluster), mocked Google Sheets

> Scope note: the audit ran on the GitHub repository, not on `D:\iitb_hospi_web` or
> `D:\iitb_techfest_hospi-app`. The Android repository was not available, so every
> Android item is reported as NOT TESTED. No production resource was touched.

---

## 1. Repository state

| Item | Result |
| --- | --- |
| Current branch | `freebuff/3cd1e293875b56cbbbf44014` (audit branch, created from `main`) |
| Working tree | Clean. No staged, unstaged or untracked changes |
| HEAD | `b4c4d88 x` |
| `origin/main` | `b4c4d88 x` — identical to HEAD (0 ahead, 0 behind) |
| Merge conflicts | None |
| Local branches | `freebuff-base`, three other chat branches, this branch. Only this branch and `main` contain the DR files |
| DR commit | `b4c4d88 x` is the single commit that adds all DR files (`git log --diff-filter=A`) |

The disaster recovery work is already committed and already merged into `main`.
There is no uncommitted or half-merged DR work in the GitHub repository. The commit
message `x` gives no history, so the split between Codex and Antigravity cannot be
reconstructed from Git.

New files added by that commit:

- `disaster_recovery.py` (228 lines) — authority, fencing, circuit breaker, merge
- `recovery_worker.py` (157 lines) — background probe/replay loop
- `migrate_disaster_recovery.sql` (148 lines) — tables, triggers, RPC
- `scripts/disaster_recovery.gs` (Apps Script, 13 KB)
- `tests/test_disaster_recovery.py` (5 tests)
- `static/disaster_recovery.js` (admin panel)

Modified: `app.py`, `sheets_sync.py`, `templates/index.html`,
`scripts/apps_script_onEdit.gs`, `tests/test_hospitality_suite.py`.

No DR section exists in `README.md` or `README.txt`. There is no deployment guide,
no runbook and no script-property list in the repository.

---

## 2. How the implementation is wired (verified in the production path)

| Mechanism | Where | Wired? |
| --- | --- | --- |
| Feature switch `DISASTER_RECOVERY_ENABLED=1` | `disaster_recovery.py:21` | Yes. Off by default; all DR code is skipped when unset |
| Authority check on every allotment | `app.py:453` `lock_for_allotment` → `dr.authorize` | Yes, called by `/api/scan`, `/api/app/allot`, `/api/allotments/<pid>/rooms`, webhook, live clear |
| Database-level fence | `migrate_disaster_recovery.sql:28-46` `dr_guard_write` statement trigger on `rooms`, `allocations`, `registrations` | Yes. Blocks writes even if an endpoint forgets to call `authorize` |
| Commit-time expiry check | `migrate_disaster_recovery.sql:58-68` `dr_expiry` deferred constraint trigger on `allocations` | Yes |
| Inventory verification + TTL | `disaster_recovery.py:132` `verify_rooms`, called from `sheets_sync.py:2741` and `:3462` | Yes |
| Sheets failure classification | `disaster_recovery.py:77` `classification` (429, 403+quota, 401/403/404, 5xx, connection, timeout) | Yes, from `validate_rooms_from_sheet` (`sheets_sync.py:2759`) and the outbox worker (`sheets_sync.py:451`) |
| Automatic failover | `disaster_recovery.py:90` `failed` → `DATABASE_ONLY` after `DR_FAILURE_THRESHOLD` (default 3) | Yes |
| Automatic recovery | `recovery_worker.py:35` `tick`, started at `app.py:2990` | Yes, 8-second loop |
| Durable outbox | `sheet_sync_outbox` (`migrate_outbox_and_sync_state.sql`) | Yes, used by allotments and by `recovery_worker` |
| Duplicate request protection | `app.py:1717` `_request_receipt` on `dr_requests` | Yes, only when the client sends `X-Request-ID` |
| Manual authority RPC | `migrate_disaster_recovery.sql:112` `dr_prepare_manual` | Yes, but see blocker B1 |
| Admin controls | `app.py:2865` `/api/disaster-recovery`, `:2913` `/resolve` | Yes, admin token only |
| Apps Script monitor | `scripts/disaster_recovery.gs` `drMonitor` | Code exists, but the trigger is not installed and the capability is not provisioned |

---

## 3. Status matrix

Status values: IMPLEMENTED AND TESTED / IMPLEMENTED BUT UNTESTED / PARTIALLY IMPLEMENTED /
NOT IMPLEMENTED / BROKEN / NOT APPLICABLE.

### A. Google Sheets outage or quota exhaustion

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| Detect HTTP 429 / quota 403 | IMPLEMENTED AND TESTED | `disaster_recovery.py:77-88`; test `test_200_allocations_three_counters_and_recovery` (429) | — | No |
| Detect 5xx, connection, timeout | IMPLEMENTED AND TESTED | same; `test_conflicting_sheet_edit_preserved` (503) | — | No |
| Permanent auth error (401/403/404) blocks and needs repair | IMPLEMENTED AND TESTED | `disaster_recovery.py:86,104`; `test_permanent_error_requires_repair` | — | No |
| Automatic entry to `DATABASE_ONLY` | IMPLEMENTED AND TESTED | `disaster_recovery.py:104-107`; test asserts mode | — | No |
| Allotments from all three counters during outage | PARTIALLY IMPLEMENTED | 200 allotments pass in `test_200_allocations_three_counters_and_recovery` | **Stops after `DR_INVENTORY_TTL_SECONDS` (default 300 s).** Measured: immediate allotment 200 OK, after TTL expiry 503 "Live room validation paused" | **B2** |
| Bypass Sheets validation only in authorized mode | IMPLEMENTED AND TESTED | `sheets_sync.py:2672-2677` returns ok only for `DATABASE_ONLY` + fresh | — | No |
| Use latest verified Supabase inventory | IMPLEMENTED | `dr_control.valid_until`; `dr_guard_write` DATABASE_ONLY branch | TTL is not refreshed during the outage | B2 |
| Persist every allotment in PostgreSQL | IMPLEMENTED AND TESTED | 200 rows in `allotment_logs`, 200 in `dr_requests` | — | No |
| Durable outbox for pending Sheets updates | IMPLEMENTED AND TESTED | `sheet_sync_outbox` count > 0 in test | — | No |
| Stale sheet cannot overwrite DB allocations | IMPLEMENTED AND TESTED | `sheets_sync.py:1877-1880` raises `IncomingAllocationEditPending`; `test_conflicting_sheet_edit_preserved` | — | No |
| Detect Sheets recovery | IMPLEMENTED AND TESTED | `recovery_worker.py:60-68`, `DR_RECOVERY_THRESHOLD` | — | No |
| Sync pending allocations automatically | IMPLEMENTED AND TESTED | `recovery_worker.py:120-135` drains up to 8 outbox jobs per tick | — | No |
| Verify consistency before returning to NORMAL | IMPLEMENTED AND TESTED | `recovery_worker.py:70-118` (rooms digest, allocations, summary, registrations, group counts) | — | No |
| Automatic return to NORMAL without admin | IMPLEMENTED AND TESTED | test asserts NORMAL after 5 ticks | — | No |
| Email / WhatsApp / live displays independent | IMPLEMENTED BUT UNTESTED | Email and WhatsApp use separate outboxes and workers (`allocation_emails.py`, `allocation_whatsapp.py`); live display reads `counter_displays` | No DR-specific test | No |

### B. Render backend outage

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| Apps Script detects backend unavailability | IMPLEMENTED BUT UNTESTED | `scripts/disaster_recovery.gs:113-170` `drMonitor`, 3 consecutive failures | Trigger not installed; no test | No |
| Prepare emergency manual operation automatically | **BROKEN** | `drFenceWithoutRender` (`:222`) calls `dr_prepare_manual` with `DR_FENCE_CAPABILITY`; the RPC requires `dr_monitor.token_hash` (`migrate_disaster_recovery.sql:117`) | **Nothing in the repository ever sets `token_hash`.** The RPC always raises `insufficient_privilege`, so no fence is created | **B1** |
| Manual authority established safely | PARTIALLY IMPLEMENTED | `dr_prepare_manual` takes `hospi_dr_io` + `hospi_allot` locks and `FOR UPDATE` on `dr_control`; requires heartbeat older than 3 min | Unreachable until B1 is fixed | B1 |
| Staff continue manual allotments in Sheets | IMPLEMENTED BUT UNTESTED | `DR Inventory <gen>` tab, `drValidate`, `drRecordEdit` | Needs a live Apps Script test | B1 |
| Manual changes recorded durably | IMPLEMENTED BUT UNTESTED | `DR Journal <gen>` tab + `dr_manual_sessions.journal` | — | B1 |
| Recovered backend cannot overwrite manual changes | IMPLEMENTED | `dr_guard_write` blocks `allocations` unless `hospi.dr_import` matches; `_push_allocations_sync` is wrapped by `@dr.sheet_writer` (`sheets_sync.py:1835`) | — | No |
| Manual allocations imported into Supabase | IMPLEMENTED AND TESTED | `app.py:2951` `/api/webhooks/recovery-monitor`; `test_manual_fence_import_and_duplicate_delivery` | Test uses the admin API, not the Apps Script path | B1 |
| Committed DB allocations preserved | IMPLEMENTED AND TESTED | import requires `_dr_db_image(cur) == sorted(base)`; test asserts one manual session and no duplicate email | — | No |
| Pending outbox reconciled safely | IMPLEMENTED AND TESTED | `recovery_worker.py:120-135` | — | No |
| NORMAL resumes automatically | IMPLEMENTED AND TESTED | test asserts NORMAL | — | No |

### C. Supabase outage

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| Allotments fail safely | IMPLEMENTED | `app.py:378-392` returns 503 "Outcome unconfirmed" on `OperationalError`/55000 | No test with a stopped database | No |
| Uncommitted allocations never shown as success | IMPLEMENTED | Transaction rollback; `run_endpoint_tx` | — | No |
| Emergency manual Sheets available independently | **NOT IMPLEMENTED** | Manual authority lives in `dr_control` / `dr_manual_sessions` in Supabase. `drFenceWithoutRender` needs Supabase | Authority cannot be granted while Supabase is down | **B3** |
| Manual changes preserved while Supabase is down | PARTIALLY IMPLEMENTED | Edits to the ordinary `Allocations` tab are kept in the sheet, but the webhook fails and nothing queues them | No durable webhook retry | B4 |
| Reconnection triggers automatic recovery | IMPLEMENTED BUT UNTESTED | `recovery_worker` tick resumes; `dr_control` persists | No test | No |
| Manual allocations reconciled into Supabase | PARTIALLY IMPLEMENTED | Only after a `MANUAL_SHEETS` session exists | Depends on B3 | B3 |
| Uncertain transaction outcomes resolved safely | IMPLEMENTED | `dr_requests` receipt + "already allotted" check | — | No |
| Duplicate allocations prevented | IMPLEMENTED AND TESTED | `hospi_allot` advisory lock, `dr_requests`, `test_manual_fence_import_and_duplicate_delivery` | — | No |
| NORMAL resumes after verification | IMPLEMENTED AND TESTED | `recovery_worker.py:110-118` | — | No |

### D. Render and Supabase outage together

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| Manual Sheets usable without either service | **NOT IMPLEMENTED** | `drMonitor` needs `data.ok` from Supabase before creating `DR Inventory` | Local (document-property) authority mode does not exist | **B3** |
| All valid manual changes recovered later | NOT IMPLEMENTED | No journal exists without a fence | — | B3 |

### E. Notification provider outages

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| SES failure does not block allotment | IMPLEMENTED AND TESTED | `allocation_emails.enqueue_safely` inside a savepoint (`app.py:1136`, `:1671`); email suite passes | — | No |
| WhatsApp failure does not block allotment | IMPLEMENTED AND TESTED | `allocation_whatsapp.enqueue_safely`; `test_allocation_whatsapp` passes | — | No |
| WhatsApp is actually implemented | IMPLEMENTED | `allocation_whatsapp.py` (649 lines), `migrate_allocation_whatsapp.sql`, 12 tests | Needs Meta credentials to run | No |
| Transfers, merges, Sheets sync, DR unaffected | IMPLEMENTED BUT UNTESTED | Separate queues and workers | No combined test | No |

### Operating modes and detection

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| Four modes exist and are constrained | IMPLEMENTED | `dr_control.mode` CHECK (`migrate_disaster_recovery.sql:4`) | — | No |
| Persistent mode state | IMPLEMENTED | `dr_control` singleton row | — | No |
| Automatic transitions | IMPLEMENTED AND TESTED | `failed`, `recovery_worker.tick` | — | No |
| Transition history | IMPLEMENTED | `dr_history` | — | No |
| Authority generation / fencing | IMPLEMENTED AND TESTED | `generation` + `hospi.dr_generation` / `hospi.dr_import`; `test_stale_instance_and_expiry_at_commit` | — | No |
| Recovery checkpoints | IMPLEMENTED | `checkpoint` = `probe` / `replay` / `conflict` / `manual` / `paused` | — | No |
| Startup guard | IMPLEMENTED | `recovery_worker.start` at import; outbox worker exits when mode ≠ NORMAL (`sheets_sync.py:427`) | — | No |
| DB reconnection guard | IMPLEMENTED BUT UNTESTED | `dr_control` read on each request | No test | No |
| Background worker restrictions | IMPLEMENTED | `@dr.sheet_writer` (`disaster_recovery.py:161`) blocks sheet writes outside NORMAL | — | No |
| Transaction-level authority | IMPLEMENTED AND TESTED | `dr_guard_write` + `dr_expiry` | — | No |
| Admin emergency overrides | IMPLEMENTED | `/api/disaster-recovery` actions `database_only`, `manual`, `pause`, `retry` | — | No |
| All mutation endpoints respect the mode | IMPLEMENTED | DB trigger covers `rooms`, `allocations`, `registrations` regardless of endpoint | `registrations` CSV upload fails in DATABASE_ONLY (acceptable) | No |
| Circuit breaker, thresholds, backoff, jitter | IMPLEMENTED | `disaster_recovery.py:99-103` (5·2^n s, capped 300 s, ±20 % jitter) | — | No |
| Cooldown / hysteresis | IMPLEMENTED | `next_probe`, `DR_RECOVERY_THRESHOLD=2` consecutive successes | — | No |
| Bounded network timeouts | IMPLEMENTED | `total_timeout=8.0`, `connect_timeout=10` | — | No |
| Ordinary quota exhaustion needs no admin click | IMPLEMENTED AND TESTED | 429 → DATABASE_ONLY automatically | — | No |
| Intermittent failures cannot flap the mode | IMPLEMENTED BUT UNTESTED | Threshold 3 + exponential backoff + 2 successes | No flapping test | No |

### Split-brain prevention

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| Advisory locks | IMPLEMENTED AND TESTED | `hospi_allot`, `hospi_dr_io`, `hospi_dr_recovery` | — | No |
| Manual authority cannot activate while automatic allotments can commit | IMPLEMENTED | `dr_prepare_manual` takes `hospi_allot` and `dr_control FOR UPDATE`; allocation tx takes `hospi_allot` + `FOR SHARE` | — | No |
| Failed health check is not proof that allotments stopped | IMPLEMENTED | Fence requires a stale **database heartbeat** (`dr_monitor.last_backend`), not an HTTP failure | — | No |
| Network partition (Render up, Apps Script cannot reach it) | IMPLEMENTED | Heartbeat stays fresh → RPC returns `Database authority retained` | No test | No |
| Stale backend instance protection | IMPLEMENTED AND TESTED | generation mismatch → `Paused` | — | No |
| In-flight transactions | IMPLEMENTED | Authority transfer waits on `hospi_allot` | — | No |
| Delayed webhooks | IMPLEMENTED | `app.py:2554-2557` rejects webhooks older than `changed_at` | — | No |
| Outbound sync already in progress | IMPLEMENTED | `@dr.sheet_writer` try-lock + `StaleOutboxClaimError` | — | No |

### Unsynchronized allocation safety (scenario 6)

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| Committed allocation, Render crashes before Sheets write | PARTIALLY IMPLEMENTED | Outbox job survives; on restart it drains only when a new allotment/webhook calls `wake_outbox_worker` | No startup drain in NORMAL mode | B5 |
| Prevent duplicate room assignment if staff use the stale sheet | IMPLEMENTED **only** through the fence | `dr_manual_sessions.base` is the DB occupancy at fence time and seeds `DR Inventory` | If no fence exists (B1/B3), the stale sheet is unprotected | B1, B3 |
| Last verified sync indicator | IMPLEMENTED | `dr_control.last_sync`, `verified_at`, `valid_until`; shown in the admin panel | — | No |
| Pending sync visibility | IMPLEMENTED | Outbox counts in `/api/disaster-recovery` | — | No |
| Uncertain occupancy detection | PARTIALLY IMPLEMENTED | `valid_until` expiry | Expiry blocks allotment but does not raise a staff-facing warning | No |
| Emergency inventory verification | IMPLEMENTED | `drActivateManual` requires an admin confirmation | — | B1 |
| Reserved emergency inventory | NOT IMPLEMENTED | — | Optional feature | No |

**What staff must do when the latest database state cannot be verified:** stop
allotting and use paper or the sealed `DR Inventory` sheet only if an administrator
has activated it. Do not use the ordinary `Allocations` tab, because it can be stale.

### Bidirectional reconciliation

| Feature | Status | Evidence | Remaining work | Blocker |
| --- | --- | --- | --- | --- |
| Baseline, DB, sheet, outbox, manual journal compared | IMPLEMENTED | `recovery_worker.py:70-118` | — | No |
| No unconditional last-write-wins | IMPLEMENTED AND TESTED | `merge_allocations` (`disaster_recovery.py:180`) raises on concurrent assignment; conflict row written | — | No |
| Conflicts preserved and reported | IMPLEMENTED AND TESTED | `dr_conflicts`; `test_conflicting_sheet_edit_preserved` | — | No |
| Duplicate participant / overbooking / gender checks | IMPLEMENTED AND TESTED | `dr.group_errors`, `drValidate` in Apps Script, `test_manual_fence_import_and_duplicate_delivery` | — | No |
| Lost transfers / merges / accidental deletes | IMPLEMENTED | `drValidate` requires `DELETE` on an empty row; incomplete transfer rejected | — | No |
| Stale room configuration overwrite | IMPLEMENTED | `rooms_digest` compared to baseline before recovery | — | No |
| Duplicate recovery operations | IMPLEMENTED | `hospi_dr_recovery` try-lock; `ON CONFLICT DO NOTHING` on conflicts | — | No |
| Idempotent, resumable recovery | IMPLEMENTED AND TESTED | checkpoint `probe` → `replay`; test ticks repeatedly | — | No |
| Explicitly authorized deletions | IMPLEMENTED | `Confirm Delete` column | — | No |

### Apps Script

| Item | Status | Evidence |
| --- | --- | --- |
| Emergency health monitor | IMPLEMENTED BUT UNTESTED | `drMonitor` |
| Status/control worksheet | IMPLEMENTED | `DR Control` |
| Manual change journal | IMPLEMENTED | `DR Journal <gen>` |
| Durable emergency markers | IMPLEMENTED | Document properties `dr_generation`, `dr_phase`, `dr_failures`, `dr_only_ready` |
| Recovery indicators | IMPLEMENTED | `drControl()` messages |
| Administrator controls | IMPLEMENTED | `drActivateManual`, `drSealManual` with `DR_ADMIN_EMAILS` check |
| Worksheet protections | IMPLEMENTED | `drProtect` |
| Operation identifiers | IMPLEMENTED | `Utilities.getUuid()` per journal event |
| Authority generation identifiers | IMPLEMENTED | `dr_generation` |
| Existing webhook compatibility | IMPLEMENTED | `onSheetEdit` calls `drRecordEdit` first, then the existing signed webhook |
| Manual cell edits | IMPLEMENTED | `drRecordEdit` |
| Multi-cell pastes | PARTIALLY IMPLEMENTED | `onEdit` sees a paste as one range; `drSnapshot` re-reads the whole tab, so a paste is captured. A paste that is not an `onEdit` event (e.g. script or API write) is not captured |
| Room transfers | IMPLEMENTED | `drSnapshot` rejects an incomplete transfer |
| Explicit deletions | IMPLEMENTED | `DELETE` marker |
| Programmatic spreadsheet changes | NOT IMPLEMENTED | `onEdit` does not fire for API/script writes; only the 1-minute `drMonitor` snapshot catches them |
| Interrupted triggers | PARTIALLY IMPLEMENTED | `drMonitor` re-reads the full tab each run; a failed `drPost` is retried on the next run |

---

## 4. Tests actually run

Environment: temporary PostgreSQL 16.2 on `127.0.0.1:55432`, mocked Google Sheets
(`FakeSpreadsheet`), `DISASTER_RECOVERY_ENABLED=1`.

| Command | Result |
| --- | --- |
| `DR_TEST_CLUSTER=... python -m unittest test_disaster_recovery -v` | **5 passed, 0 failed** (5.5 s) |
| `python -m unittest test_hospitality_suite test_allocation_emails test_allocation_whatsapp test_registrations_csv` | **75 passed, 23 skipped, 0 failed** (10.6 s) |
| Extra probe: allotment after inventory TTL expiry | **200 OK immediately, 503 after expiry** (confirms B2) |

DR tests that passed:

1. `test_200_allocations_three_counters_and_recovery` — 429 failover, 200 concurrent allotments from 3 counters, outbox growth, 5 recovery ticks, return to NORMAL, sheet roster and Allotted Rooms verified.
2. `test_conflicting_sheet_edit_preserved` — 503 failover, manual sheet row preserved, conflict recorded, further allotments blocked.
3. `test_stale_instance_and_expiry_at_commit` — write fenced in DATABASE_ONLY, commit rejected when `valid_until` expires.
4. `test_permanent_error_requires_repair` — 401 sets `blocked`, recovery moves to RECOVERING.
5. `test_manual_fence_import_and_duplicate_delivery` — admin manual fence, allotments blocked, sheet push paused, duplicate sealed delivery idempotent, import to NORMAL, no duplicate email.

Requested scenarios **NOT TESTED** (no test exists, or infrastructure missing):

- Render outage followed by manual Sheets allotments (Apps Script path)
- Supabase outage, and simultaneous Render + Supabase outage
- Backend restart during MANUAL_SHEETS or during recovery
- Interrupted recovery and resumption
- Conflicting pending outbox entries
- Unsynchronized committed allocation before an outage
- Room transfers and group merges during outages
- Delayed webhook handling
- Concurrent mode transitions
- Network partitions
- Database connection loss immediately after commit
- Notification independence during DR
- Android API compatibility (repository not available)
- Real Google Sheets integration (`tests/test_real_integration.py` needs `TEST_DATABASE_URL` and `TEST_GOOGLE_SHEET_ID`; not run)

---

## 5. Performance and quota impact (code inspection, not measured)

- Extra Sheets API calls in NORMAL mode: **none**. `recovery_worker` only reads Sheets in `DATABASE_ONLY` / `RECOVERING`.
- Extra database queries per allotment: about 2 `SELECT` on `dr_control` (`validate_rooms_from_sheet` status + `authorize` in `lock_for_allotment`), 1 `UPDATE` in `verify_rooms`, and 1 `SELECT ... FOR SHARE` per write statement from `dr_guard_write`.
- Extra background work: one thread, one tick every 8 s, 1–2 queries per tick.
- No external network call inside an allocation transaction. Room validation happens before the lock; the outbox worker holds `hospi_dr_io` across Sheets I/O by design.
- Existing intervals are unchanged: `SHEET_SYNC_INTERVAL=8`, `STATS_SYNC_INTERVAL=45`, live display 750 ms, website polling 2.5 s.
- Lock contention: `hospi_allot` is still the single serialization point; DR adds `hospi_dr_io` (try-lock, non-blocking) and `hospi_dr_recovery` (try-lock).
- No measurement was made. These are static observations.

---

## 6. Deployment blockers

**B1 — Manual authority cannot be established when Render is down.**
`dr_prepare_manual` requires `dr_monitor.token_hash = sha256(capability)`
(`migrate_disaster_recovery.sql:117`). Nothing in the repository sets that column.
The Apps Script path (`drFenceWithoutRender`) therefore always fails with
`insufficient_privilege`, and no `DR Inventory` tab is created. Scenario B does not
work until an administrator provisions the hash with SQL.

**B2 — DATABASE_ONLY stops allotting after the inventory TTL.**
`valid_until` is only extended when `mode='NORMAL'` (`disaster_recovery.py:140-142`).
Default TTL is 300 s. Measured: allotment returns 503 after expiry. A quota outage
longer than the TTL stops all three counters. Workaround: set
`DR_INVENTORY_TTL_SECONDS=3600` (the code caps it at 3600 s), which still stops after
one hour.

**B3 — No manual authority when Supabase is down.**
Authority and the manual journal are stored in Supabase. With Supabase down, the
Apps Script cannot fence, so scenarios C and D have no authorized manual mode. Staff
must use paper. This does not meet the stated requirement.

**B4 — A webhook lost during a Render outage is never replayed.**
Apps Script retries 3 times, then throws. The edit stays in the sheet, and
`_push_allocations_sync` refuses to overwrite it (`IncomingAllocationEditPending`),
so the outbox job defers indefinitely. The edit is applied only when someone edits
the sheet again after Render is back.

**B5 — Pending outbox after a restart in NORMAL mode drains only on new activity.**
There is no startup call to `wake_outbox_worker`. A restart with pending jobs and no
new allotment or webhook leaves them pending. In `DATABASE_ONLY` / `RECOVERING` the
recovery worker drains them every 8 s.

**B6 — RLS without policies.**
`dr_control`, `dr_history`, `dr_baseline`, `dr_conflicts`, `dr_requests`,
`dr_manual_sessions` and `dr_monitor` have RLS enabled and no policies. The
application role must be the table owner or have `BYPASSRLS`. With a restricted
role, `dr.state` finds no row and every allotment returns 503.

---

## 7. Deployment instructions

### 7.1 Git

- Branch: `main`, commit `b4c4d88`. The DR work is already committed and merged.
- Working tree clean; no conflicts; `main` equals `origin/main`.
- No commit, push or merge is needed for the DR code itself.
- If `D:\iitb_hospi_web` differs from GitHub, compare first:
  `git fetch origin && git status && git diff origin/main --stat`.
  Do not reset or stash. Commit local work on a branch, then open a PR.

### 7.2 Supabase migrations

Apply in this order. All are additive and idempotent except `schema_postgres.sql`,
which is the base schema and must not be re-run on an existing database.

1. `schema_postgres.sql` (base — already applied)
2. `migrate_allotment_history.sql`
3. `migrate_runtime_tables.sql`
4. `migrate_outbox_and_sync_state.sql`
5. `migrate_phase3_consistency.sql`
6. `migrate_allocation_transfer.sql`
7. `migrate_counter_displays.sql`
8. `migrate_allocation_emails.sql`
9. `migrate_allocation_whatsapp.sql`
10. `migrate_disaster_recovery.sql` ← **new, required**

Read-only checks (run before and after):

```sql
SELECT to_regclass('public.sheet_sync_outbox') AS outbox,
       to_regclass('public.sync_state')       AS sync_state,
       to_regclass('public.webhook_nonces')   AS nonces,
       to_regclass('public.dr_control')       AS dr_control,
       to_regclass('public.dr_monitor')       AS dr_monitor;

SELECT column_name FROM information_schema.columns
WHERE table_schema='public' AND table_name='rooms'
  AND column_name IN ('edit_frozen','config_version','last_config_source','sheet_updated_at');

SELECT tgname FROM pg_trigger
WHERE tgname IN ('dr_guard','dr_expiry','dr_inventory_change');

SELECT proname FROM pg_proc
WHERE proname IN ('dr_prepare_manual','dr_census','dr_guard_write','dr_expiry_check');

SELECT mode, generation, blocked, checkpoint, reason FROM public.dr_control;
```

Expected: all five tables non-null; four room columns; three triggers; four
functions; one `dr_control` row with `mode='NORMAL'`, `generation=1`.

Rollback: do **not** drop `sheet_sync_outbox` (pending jobs). To disable DR safely,
set `DISASTER_RECOVERY_ENABLED=0` and redeploy. The tables and triggers stay; the
triggers allow all writes when the mode is `NORMAL`, and `dr_guard_write` still
enforces the stored mode, so leave the row at `NORMAL`.

### 7.3 Render

New environment variables:

| Variable | Value | Default |
| --- | --- | --- |
| `DISASTER_RECOVERY_ENABLED` | `1` | unset (off) |
| `DR_FAILURE_THRESHOLD` | `3` | 3 |
| `DR_RECOVERY_THRESHOLD` | `2` | 2 |
| `DR_INVENTORY_TTL_SECONDS` | `300`–`3600` | 300 |

Keep unchanged: `DATABASE_URL`, `SHEETS_WEBHOOK_SECRET`, `GOOGLE_SHEET_ID`,
service-account credentials, `SHEET_SYNC_INTERVAL=8`, `STATS_SYNC_INTERVAL=45`,
SMTP and WhatsApp variables.

- Start command: no change (`gunicorn app:app`).
- No new Render service is required. The recovery loop is a thread inside the web
  service; advisory locks make extra Gunicorn workers safe.
- Deploy order: migrations first, then the environment variable, then restart.
- After restart, open `/api/disaster-recovery` as an admin and confirm
  `control.mode = NORMAL`.

### 7.4 Google Sheets and Apps Script

Files:

- **Add** `scripts/disaster_recovery.gs` to the existing bound project.
- **Replace** `scripts/apps_script_onEdit.gs` (it now calls `drRecordEdit` first).

Script properties:

| Property | Purpose |
| --- | --- |
| `WEBHOOK_URL` | existing, `https://<host>/api/webhooks/sheets-edit` |
| `SHEETS_WEBHOOK_SECRET` | existing, same value as Render |
| `ALLOC_TAB_NAME` | optional, default `Allocations` |
| `DR_ADMIN_EMAILS` | comma-separated admin Google accounts (required by `drProtect`) |
| `DR_OPERATOR_EMAILS` | comma-separated staff accounts allowed to edit the manual sheet |
| `DR_SUPABASE_URL` | `https://<project>.supabase.co` (no path) |
| `DR_PUBLISHABLE_KEY` | Supabase anon/publishable key |
| `DR_FENCE_CAPABILITY` | long random secret, generated by the administrator |

Triggers:

| Function | Event source | Type | Frequency |
| --- | --- | --- | --- |
| `onSheetEdit` | From spreadsheet | On edit | every edit |
| `onSheetChange` | From spreadsheet | On change | every structural change |
| `drMonitor` | Time-driven | Minutes timer | every 1 minute |

Install: Apps Script editor → Triggers → Add Trigger, for each row above. Authorize
the script with the account that owns the spreadsheet.

Worksheets created automatically: `DR Control`, `DR Inventory <generation>`,
`DR Journal <generation>`, `DR Rooms <generation>`, `DR Groups <generation>`.
Protections are applied by `drProtect`; `DR_ADMIN_EMAILS` must be set first.

**Required manual SQL step (fixes B1).** After choosing `DR_FENCE_CAPABILITY`, run
once in Supabase:

```sql
UPDATE public.dr_monitor
SET token_hash = sha256(convert_to('<the same capability value>', 'UTF8'));
```

Verify with `SELECT token_hash IS NOT NULL FROM public.dr_monitor;` → `t`.
Without this step, the Render-outage handoff cannot start.

Verification: open the spreadsheet, run `drMonitor` manually once. `DR Control` must
show `NORMAL. Automatic counters active.` A second run must not create a manual tab.

### 7.5 Android

- The audited repository contains no Android code. Compatibility is **NOT TESTED**.
- API contract: `/api/scan` and `/api/app/allot` keep their success shape. New
  behaviour is a `503` with `retryable: true` when allotment is paused, and an
  optional `X-Request-ID` header for duplicate protection.
- The existing APK stays compatible **if** it already handles non-200 responses.
  An updated APK is recommended to show the paused message and to send
  `X-Request-ID`. Do not build the emergency app.

---

## 8. Operating guide after deployment

| Scenario | Detection | Automatic action | What staff see | Allotments | Stored in | Email / WhatsApp | On recovery | Admin action |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A. Sheets quota exhausted | 429/403 quota from validation | After 3 failures → `DATABASE_ONLY` | 503 "paused" only after TTL; before that normal | Continue for up to `DR_INVENTORY_TTL_SECONDS` | PostgreSQL + outbox | Continue (separate queues) | Probe every 5–300 s, 2 successes → `RECOVERING` → replay → `NORMAL` | None if the outage is shorter than the TTL. For longer outages, raise the TTL or accept a pause |
| B. Sheets unavailable (5xx/timeout) | Same classifier | Same as A | Same as A | Same as A | Same as A | Continue | Same as A | None |
| C. Render crashes | Apps Script `drMonitor` fails 3 times | Tries `drFenceWithoutRender`; needs B1 fixed | `DR Control` message | Website/Android down; manual only if fenced | Sheet journal + Supabase | Email/WhatsApp workers stop with Render | Manual seal → import → `RECOVERING` → `NORMAL` | Activate manual (`drActivateManual`) after checking physical rooms |
| D. Supabase crashes | Render returns 5xx; Apps Script fails | None (no authority store) | `DR Control`: "Backend or database unreachable" | Website/Android fail with 503; no authorized manual mode | Paper | Stop | After Supabase returns, verify and resume | Use paper; reconcile by hand. **B3** |
| E. Both crash | Same as D | None | Same as D | Paper only | Paper | Stop | Same as D | Same as D |
| F. Render restarts during an outage | Startup reads `dr_control` | Mode is kept; outbox worker stays off outside NORMAL | Unchanged | Unchanged | Unchanged | Resume with Render | Recovery continues from the checkpoint | None |
| G. Services recover with pending allocations | Probe succeeds | `RECOVERING`, drain outbox (8 jobs/tick), verify, `NORMAL` | Admin panel shows generation and outbox | Resume | PostgreSQL + outbox | Resume | Automatic | None unless a conflict appears |
| H. Conflicting manual and automatic allocations | Image comparison fails | `checkpoint='conflict'`, writes stay fenced | Admin panel lists the conflict | Paused | Both versions in `dr_conflicts` | Continue | Waits for a decision | Choose "Use database" or "Use worksheet" in the admin panel |
| I. SES fails | SMTP error | Retries with backoff; queue keeps rows | Registrations shows email status | Continue | `allocation_email_outbox` | Email delayed, WhatsApp unaffected | Automatic retry | None |
| J. WhatsApp fails | Meta error | Retries; pauses 300 s on auth/template errors | Registrations shows WhatsApp status | Continue | `allocation_whatsapp_outbox` | WhatsApp delayed, email unaffected | Automatic retry | Fix the Meta template or token |

Worked examples:

- **200 groups allotted while Sheets is unavailable:** all 200 commit to PostgreSQL,
  200 outbox jobs queue, and the sheet catches up during `RECOVERING`. This is
  covered by a passing test. It works only inside the inventory TTL.
- **100 groups manually allotted while Supabase is unavailable:** not supported as an
  authorized flow (B3). The rows stay in the sheet, but no journal or import exists.
- **An allocation committed immediately before Render crashes:** the row is in
  PostgreSQL and the outbox. After restart it is pushed when the next allotment or
  webhook wakes the worker (B5), or within 8 s once the mode is `DATABASE_ONLY` /
  `RECOVERING`. If a manual fence is created, the row is already in the seeded
  `DR Inventory`, so staff cannot resell the bed.

---

## 9. Post-deployment smoke test (safe, production)

Do not crash production and do not exhaust the real quota. Use a staging copy for
failure injection.

1. `SELECT mode, generation, blocked, checkpoint FROM public.dr_control;` → `NORMAL`, `1`, `f`, `idle`.
2. Run the migration verification queries from 7.2.
3. In Apps Script, run `drMonitor` manually. `DR Control` shows `NORMAL`.
4. Edit one cell in `Allocations`; confirm the webhook returns 200 in Apps Script logs
   and the change appears on the website.
5. Allot one synthetic booking from the website; confirm rooms, Allotted Rooms and
   the live display.
6. Allot one synthetic booking from Android; confirm the same.
7. Check all three live displays update.
8. Confirm `sheet_sync_outbox` has no `pending` rows older than 2 minutes.
9. Confirm `allocation_email_outbox` and `allocation_whatsapp_outbox` statuses.
10. In staging only: revoke the Sheets service account or return 429 from a mock,
    and confirm `DATABASE_ONLY` after 3 failures.
11. In staging only: restore Sheets and confirm `NORMAL` within about 1 minute.
12. In staging only: stop Render, wait 4 minutes, and confirm the `DR Inventory` tab
    appears (after B1 is fixed).
13. Confirm `dr_conflicts` is empty.
14. Confirm the admin panel shows the generation, outbox counts and history.

---

## 10. Final verdict

**Overall completion:** the core automatic failover and recovery engine is real,
wired into the production path, and passes 5 integration tests on real PostgreSQL.
The manual/emergency half is incomplete.

**Working:** 429/5xx/auth classification, automatic `DATABASE_ONLY`, allotments from
three counters inside the TTL, durable outbox, stale-sheet protection, automatic
probe/replay/verify/return to `NORMAL`, conflict preservation, generation fencing,
advisory locks, deferred commit expiry, duplicate request receipts, email and
WhatsApp independence.

**Incomplete:** manual authority provisioning (B1), long-outage allotment (B2),
Supabase-down manual mode (B3), webhook replay (B4), startup outbox drain (B5),
RLS role requirement (B6), DR documentation, Android verification.

**Critical blockers:** B1, B2, B3.

**Non-critical improvements:** B4, B5, B6, a DR section in the README, a
staff-facing warning when `valid_until` expires, and a test for the Apps Script path.

**Tests:** 5 DR tests passed, 75 regression tests passed (23 skipped), 0 failed.
Most of the 32 requested scenarios are NOT TESTED.

**Deployment recommendation:** not yet.

**Next actions, in order:**

1. Decide the maximum outage you must survive, then set `DR_INVENTORY_TTL_SECONDS`
   (300–3600). Accept that allotments pause after it.
2. Fix B1: add the `dr_monitor.token_hash` provisioning step (SQL above) and document it.
3. Decide whether Supabase-down manual operation is required. If yes, design a local
   Apps Script authority mode; if no, document paper fallback.
4. Apply the migrations in order and run the verification queries.
5. Install the Apps Script files, properties and three triggers.
6. Run the smoke test in staging, including the Render-stop test.
7. Deploy to Render with `DISASTER_RECOVERY_ENABLED=1`.
8. Verify the Android app handles 503 and sends `X-Request-ID`.

**Additional infrastructure cost:** none. No new service, no new paid dependency.

**Remaining operational risks:** a Sheets outage longer than the TTL stops allotment;
a Render outage cannot hand off to manual until B1 is fixed; a Supabase outage has no
authorized manual mode; a lost webhook needs a second edit; a restricted database
role breaks DR through RLS.

### Final verdict

**NOT READY — FIXES REQUIRED**
