# Phase 2: authoritative inventory and emergency operations

Implementation only; no production activation or deployment. Continue existing codex/backup-phase1 and feat/backup-recovery-integration branches. All Phase 1 work remains uncommitted.

## Implemented

- Canonical web app loads Code.gs, Allocator.gs and Ledger.gs in the existing bound project. Existing signed backend organizer handlers are untouched. Removed obsolete backup edit-trigger installers: no extra organizer trigger is required. Standard doPost/doGet remain unique entrypoints; all helpers are namespaced.
- Fixed Phase 1 wire-action and SPREADSHEET_ID string names inadvertently changed during helper namespacing.
- Schema v2 is captured by dr_census inside the existing fence transaction. It includes generation, transaction/session snapshot timestamp, committed base in the outer grant, raw/effective capacity, priority, cleaning, lock, passwords, canonical fill order, readiness setting, group counts/merge parents and minimal registration display data. Email/phone are not exported. Existing RPC signature/history remain; the two-argument RPC additionally accepts supported_schema:2 and rejects unsupported versions before fencing. Capability authentication is checked before census work.
- Protected shared grant and append-only operation registry replace ordinary Sheets occupancy as the emergency authority. A prepared operation stores its full request and authenticated identity. Validated state is chunked into a protected state worksheet, read back, hashed, and published by a single commit-digest cell. No success until that cell is flushed/read back. Prepared operations are completed deterministically before another mutation; malformed or unverifiable state blocks progress. CacheService is never an authority or idempotency source.
- The real Apps Script allocator is generated from the retained JS allocator, namespaced without algorithm changes. The server plans allocations using complete authoritative inventory, counts and fill order. It ignores client allocation proposals as authority; transfers are independently validated.
- Transfers replace source occupancy in the new committed state, with destination capacity/gender/readiness checks. State rereads cannot resurrect the source. Stable generation-bound payload hashes reject operation-ID reuse with changed content.
- Merges retain existing members, flatten an unallocated subgroup like the main backend, reject self/duplicate/conflicting membership and recompute gender totals. Final merge history includes prior parent relationships.
- The sealed backend importer validates merges and imports them in the same transaction/savepoint as allocation rows. Replay checks rows+journal+merges. Recovery registration writes use a transaction-local generation setting and a column guard restricting changes to Merged Into; the allocation fence remains intact. Invalid merges roll back, leave MANUAL_SHEETS and do not modify participants.
- Packaged API persists uncertain operation payloads through the existing store, reusing them after request reconstruction/restart. Server identity is authenticated; snapshot history/merge/occupancy is read from the shared ledger. Packaged UI sums selected merges through the existing registry and displays committed occupancy.

## Organizer coordination

No Editing checkbox or change to the eight hostel columns. During ACTIVE, discovered room worksheets are protected; ordinary human edits do not share ScriptLock. configuration-pause with an authenticated counter and generation first writes CONFIG_PAUSED, then removes only BACKUP_EMERGENCY_CONFIG protections. Organizers edit the existing worksheets. configuration-resume with a fresh stable operationId first reinstates protections, reads and validates the entire configuration, rejects duplicate identities, invalid rows, removed occupied rooms, capacity below occupancy and gender changes to occupied rooms, then publishes a configuration ledger revision and restores ACTIVE. New rooms/hostels are included; new hostels append to the saved per-gender fill order. The aggregate Rooms tab is ignored when per-hostel room tabs exist, matching backend discovery.

This is an explicit pause/edit/validate/resume API workflow; the existing UI has no organizer coordination buttons yet. No direct edits are silently promoted while allocation runs. Protection failures keep allocation paused. Sheet owners and script-project editors can bypass protections: staging must confirm editor lists, script ownership, domain access and the agreed owner procedure. ScriptLock coordinates this web app's mutations only; it does not lock human edits, the backend DocumentLock or external API clients. No ordinary Sheets allocation rows are written by emergency commits. Existing signed edit/change handlers and outbox remain unchanged; their queued emergency edits must be reviewed at final reconciliation.

## Migration and rollout boundary

New additive migration in the backend: migrate_backup_phase2.sql, AFTER migrate_backup_recovery.sql. Adds dr_manual_sessions.merges, replaces the census function, adds the supported-schema RPC overload, and adds narrow generation/column recovery-merge guards. Applied only to disposable local test databases. Backend code requires this migration before deployment, but no deployment is authorized here. DR stays disabled by default. Existing old fenced sessions/censuses are retained; unsupported grants fail closed rather than being retroactively upgraded.

Automatic handback is still rejected by the web app. No call automatically seals or un-fences. Phase 3 must implement coordinated freeze, immutable rows+journal+merges (plus validated configuration revisions), exact retransmission, response verification and authority restoration only after NORMAL. Newly added emergency rooms/configuration changes also require an approved reconciliation/import path: the current allocation importer uses existing DB rooms and safely rejects unknown/incompatible ones. Do not reopen the main system merely because ledger operations are valid.

## Actual validation

- node --test tests/*.test.mjs: 88 passed, zero failed/skipped. All original 74 tests remain. Existing Python-vs-JS parity retains 260 fixtures; an additional test compares all 260 against the generated Apps Script planner.
- New real-handler/packaged-client coverage: three counter requests, same PID, last-bed contention, four unsynchronized main beds, stale generation, expired auth, changed payload under same ID, lost responses, crashes before and after every mocked durable write boundary, state reread after transfer, merge/subgroup flattening, configuration pause/new hostels, rejected capacity/inventory changes, no Render/Supabase dependency after grant, and pre-handoff outage/missing census refusal.
- Backend DR: 35 test executions passed on fresh PostgreSQL 17.12 databases at loopback port 55494. Count includes inherited executions in the existing suite. Tests include v2 privacy/config export, subgroup merge import/replay identity, invalid merge rollback and column/fence enforcement.
- Hospitality regression: 39 passed with existing isolated SQLite shim/fake Sheets.
- Email/WhatsApp/CSV: 36 passed using the isolated hospi_pr_test DB and mocked transports. Initial credential-free run skipped 23 DB cases; the final database-backed run passed all 36. Pool teardown warnings occurred; tests reported OK.
- git diff --check passed in both repositories. Main Android repository unchanged. No physical Android or deployed Apps Script test was performed.

Logs are in ../audit/phase2-*.log. Mocked ScriptLock/Spreadsheet services cannot establish real Google execution timing, authorization, quota or multi-cell failure guarantees. A torn/unverifiable registry/blob read blocks operations; local fault injection models request errors around individual durable API calls, not every possible Google internal corruption.

## Normal allotment performance

Same local harness: 7,000 registrations, 49 rooms, 120 warm requests, three counters, mocked Sheets/background push disabled, DR disabled (the repository default). No normal allocator changes, per-allotment census export, added worker or foreground Sheets calls.

| Run | Median ms | p95 ms | SQL executes/request | Foreground Sheets/request |
|---|---:|---:|---:|---:|
| Original baseline |20.38|26.68|19|0|
| First changed run |27.06|33.86|19|0|
| Paired baseline repeat, without Phase 2 migration |27.21|39.37|19|0|
| Paired changed repeat, with Phase 2 migration |23.28|30.63|19|0|

Each run had 2,280 cursor executes. Cold room validation had 9 executes and one executemany in both. Timing variance prevents a general performance claim; stable SQL and Sheets counts show no added foreground I/O. The narrow row guard uses a WHEN condition so ordinary registration updates do not invoke its function.

## Remaining safety limits and Phase 3 prerequisites

- Keep production allocation disabled until staging/owner-protection and full recovery drills pass. Handback remains intentionally disabled.
- Emergency ledger prioritizes recoverability over throughput: a protected state worksheet per operation and full history verification grow workbook/API usage. Event-scale Apps Script quotas and workbook limits are NOT established by existing FakeBackupServer scale tests. Ledger compaction/batched storage must preserve pending-operation safety and historical audit before any optimization.
- A malformed prepared record or lost/corrupt blob blocks further mutations; administrator recovery must preserve the ledger. Grant-install failures can leave an orphan protected sheet and a database fence; no unsafe automatic reset is attempted.
- The explicit configuration API exists; organizer UI/provisioning and strict owner/external-writer procedures need staging validation. Room configuration reconciliation is a Phase 3 prerequisite, especially for newly added rooms.
- Android SDK/JDK/bundling/device checks from Phase 1 remain. SQLite's bare browser package import still needs packaging before an actual APK can exercise these changes.
- Pre-handoff Supabase failure stays closed. After a verified persisted grant, allocation uses no Supabase/Render calls. No new main-write authority architecture was introduced.
- Existing main UI, allocator/model, Keystore and native app are preserved. No new branch, commit, push, migration to production, deployment or DR enablement occurred.

Await approval before Phase 3.

## Modified files

Backup (includes preserved uncommitted Phase 1 work): README.md; app/src/{api,db,protocol}.js; backup-app/public/src/{api,db,protocol,backup-init}.js; apps-script/Code.gs; new apps-script/{Allocator,Ledger}.gs; deleted unsafe duplicate backup-app/Code.gs; tests/allocator_parity.test.mjs; tests/phase1-real-handlers.test.mjs; new tests/{phase2-real-handlers.test,real-script-harness}.mjs; new tools/generate-apps-script-planner.mjs; docs/PHASE1.md and docs/PHASE2.md; local audit reports/logs/benchmark runner under audit/.

Backend: app.py; disaster_recovery.py; BACKUP_INTEGRATION_CONTRACT.md; tests/test_disaster_recovery.py; new migrate_backup_phase2.sql and BACKUP_PHASE2_IMPLEMENTATION.md. Normal allocator, sheets_sync, recovery worker, notifications and main Android sources were not changed.

Final targeted backend rerun after capability-preflight hardening: 3 Phase 2 tests passed. The disposable PostgreSQL server was stopped after validation. No production connection was used.
