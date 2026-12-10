# Backup APK integration contract

This contract describes the web branch. Confirm it with Freebuff before activation. The backup APK owns the emergency allocation UI. Disaster recovery is disabled unless Render sets `DISASTER_RECOVERY_ENABLED=1`.

## Interfaces

| Interface | Authentication | Purpose |
| --- | --- | --- |
| `POST https://<project>.supabase.co/rest/v1/rpc/dr_prepare_manual` | Supabase publishable or anon key in `apikey` and JSON `{"capability":"<provisioned token>"}` | Independent authority transfer when Render's heartbeat is older than three minutes, the database is reachable, verified inventory is current, and the writer locks can be obtained. |
| `POST /api/webhooks/recovery-monitor` with `{}` | Existing `Authorization: Bearer <SHEETS_WEBHOOK_SECRET>` | Report current mode and generation. If fenced, also return its committed `base` and `census`. |
| `POST /api/webhooks/recovery-monitor` with `action: "sealed"` or `"local_sealed"` | Same existing trusted server credential | Final full snapshot and journal import for the active fenced generation. Both action names require a valid fence. |
| `GET /api/recovery-status` | Desk session or operator bearer | Read mode, inventory age, extended window and automatic permission. HTTP 503 means status is unknown. |
| `GET/POST /api/disaster-recovery` and `POST /api/disaster-recovery/resolve` | Administrator desk session or bearer | Read and operate recovery controls. Existing admin action names remain, including `manual` for a supervised fence and snapshot. |

The raw capability and webhook secret are trusted-server credentials. Store them in approved server-side configuration or trusted Apps Script properties. An APK binary cannot keep a shared secret. Use a trusted intermediary to perform the RPC and submit sealed data if APK operators cannot safely be issued those credentials. The repository currently has no separate device credential or APK key provisioning service. Never embed Supabase owner credentials or service-role keys. The SQL helper `dr_provision_capability(text)` is for the migration owner, and `dr_census()` is a database function for trusted roles.

## Authority and census

`NORMAL` allows main allotments with Sheets validation. `DATABASE_ONLY` allows main allotments after verified inventory checks within the database authority window. `MANUAL_SHEETS` is the legacy wire name for fenced backup authority. Main allotments and ordinary synchronization are paused. `RECOVERING` pauses both allocation interfaces while verification and outbox replay finish. Treat an absent or unknown mode as closed.

A successful RPC or fenced health response contains:

```json
{
  "ok": true,
  "mode": "MANUAL_SHEETS",
  "generation": 42,
  "snapshot_at": "2026-12-10T05:55:00Z",
  "base": [["Hostel A", 101, "pay_1", "pay_1"]],
  "census": {
    "rooms": [["Hostel A", 101, "Boys", 4, true]],
    "groups": [["pay_1", 2, 0, null]],
    "ready": true
  }
}
```

Each base row is a hostel, numeric room, then one Payment ID per occupied bed. Repeat an ID for multiple beds. Each room is hostel, numeric room, gender, effective capacity, and readiness. Each group is Payment ID, male count, female count, and nullable merged-into leader ID. `ready` controls the readiness requirement. Treat the response as an atomic snapshot for its generation and persist the complete response before offering any allocation. Bind all local writes to that generation. Blank, partial, unverifiable or stale inventory means stop. This contract does not reserve beds for unfenced offline use. If Supabase is already unavailable before handoff, record arrivals without issuing rooms or keys.

The generation is a monotonically increasing database-issued fencing identity. Retrying a fence request for the existing active session returns its unchanged census. Treat `ok:false` and an error reason as a closed grant even if PostgREST returns HTTP 200. Handle transport failure, 401/403 and other unexpected responses as unverified.

## Final journal and handback

Freeze local writes durably before submitting a seal. Preserve the original snapshot and journal for retries. A complete allocation snapshot uses the established Sheets field names:

```json
{
  "action": "sealed",
  "generation": 42,
  "base": [["Hostel A", 101, "pay_1", "pay_1"]],
  "rows": [
    {"Hostel Name":"Hostel A","Room Number":101,"Mem 1":"pay_1","Mem 2":"pay_1"},
    {"Hostel Name":"Hostel A","Room Number":102,"Mem 1":"pay_2"}
  ],
  "journal": [["operation-1","2026-12-10T06:00:00Z","operator-id",42,"room-key","previous","new","add"]]
}
```

Use `Mem 1` through `Mem 5`. Remove an entire committed allocation only through an eligible empty source row with `Confirm Delete` set to `DELETE`, following the existing transfer validation. Journal data is preserved as audit JSON. Include stable operation ID, time, operator identity when available, generation, room key, prior and new state and action. Legacy journal arrays remain accepted. The importer validates the resulting full snapshot and uses exact sealed-payload replay per generation for idempotency. It does not currently replay individual journal entries. Retry with identical rows and journal. Never start a new local session after sealing, even if the response was lost.

A successful seal enters RECOVERING and returns the new generation. An identical accepted retransmission returns `ok:true,duplicate:true` and the current mode and generation. HTTP 409 means the fence, baseline or allocation validation failed. Preserve the journal, stop allocation and escalate. Authentication failure returns HTTP 403. Treat server or network errors as uncertain delivery and retry the same sealed payload. Main resumes automatically only after its worker validates committed state and completes conflict-free Sheets recovery. The backup client stays frozen after sealing.

## Apps Script and Render configuration

Existing `WEBHOOK_URL` points at `/api/webhooks/sheets-edit`. Set its matching `SHEETS_WEBHOOK_SECRET`. Keep `DR_ADMIN_EMAILS` for restricted status, reference and queue sheets. `ALLOC_TAB_NAME` remains optional. `DR_OPERATOR_EMAILS` is unused by this script and requires no setup. `DR_SUPABASE_URL`, `DR_PUBLISHABLE_KEY`, `DR_FENCE_CAPABILITY` configure the existing RPC helper where trusted code invokes it. Install existing `onSheetEdit` and `onSheetChange` spreadsheet triggers, and `drFlushWebhooks` at one minute. Retain the `drMonitor` trigger if the backup integration uses the worksheet status or reference export. It never requests a fence or submits a seal. Review and remove any obsolete triggers targeting retired staff functions during the approved cutover. Historical emergency worksheets and journals stay in place. Verify legacy sheet protections separately during staging.

The monitor may send `{"known_generation":42}`. When that generation is still active, the health response omits the census and base. Request with `{}` whenever the client needs the complete fenced snapshot.

## Schema v2 implementation (local, not deployed)

See [Phase 2 implementation and validation](BACKUP_PHASE2_IMPLEMENTATION.md). After the additive migrate_backup_phase2.sql migration, the atomic stored census includes schema_version:2, generation, immutable snapshot_at, room_details (raw capacity/bed/priority/cleaning/lock/password), canonical fill_order, minimal registrations without email/phone, and existing groups/rooms/ready. The outer base remains the complete committed allocation image. A compatible client may call dr_prepare_manual with capability and supported_schema:2; unsupported schema is refused before authority transfer. The legacy one-argument RPC remains available.

A sealed payload may additionally include merges: [{operation_id,leader_payment_id,member_payment_ids,previous_merged_into}]. Prior parent identities are checked, subgroup children must be included, cycles/conflicting ownership are refused, and merges are applied in the same import savepoint as allocations. Exact accepted replay requires matching rows, journal AND merges. No client should submit or claim automatic handback until coordinated Phase 3 sealing is implemented. Validated emergency configuration revisions require explicit final reconciliation; they are not silently imported by allocation rows.
