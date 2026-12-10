# Backup recovery implementation and rollout

The web branch retains automatic database-only operation for a Sheets outage and uses the existing outbox for replay. Backup allocation requires a verified PostgreSQL fence. The repository continues to default to disaster recovery disabled.

The [cleanup report](DISASTER_RECOVERY_CLEANUP.md) records the retired staff workflow, remaining compatibility surfaces, and regression results after cleanup.

| Audit item | Change |
| --- | --- |
| B1 | Retained owner-only capability provisioning and the independent RPC. New handoffs require recent verified inventory. The canonical census is stored in the session row and the API includes its capture timestamp. Apps Script stores a generation reference with protected reference worksheets instead of putting the whole census into one property. |
| B2 | Group verification recognizes split and merged groups. A commit-time gate enforces the applicable authority deadline even if the other timestamp remains fresh. |
| B3 | Staff worksheet activation and local fallback are disabled. Existing fenced journal action names remain. Unfenced local submissions fail closed. Successful seal changes authority and queues synchronization in the same PostgreSQL transaction. |
| B4 | Edit and discovery handlers queue failed delivery including transport exceptions. Replay requires an application acknowledgement and rejects edits from before the current generation. |
| B5 | NORMAL recovery ticks can wake the existing outbox after a database reconnection. Existing abandoned claim handling remains. |
| B6 | The role helper replaces the RLS policy when the dedicated application role rotates and refuses anonymous or authenticated public API role names. |

## Deployment sequence after approval

1. Rehearse on isolated PostgreSQL and a staging workbook with the Freebuff APK or a contract-compatible client. Verify role rotation, the REST fence, complete census storage, stale client rejection, offline freeze/seal, and a full recovery back to NORMAL. Test the existing main APK on staging.
2. Verify existing migrations and back up the database and workbook. Apply only missing additive SQL in order: `migrate_disaster_recovery.sql`, `migrate_disaster_recovery_completion.sql`, then `migrate_backup_recovery.sql`. The base schema script drops operational tables and is for isolated bootstrap.
3. Run `dr_grant_app_role` as migration owner if using a restricted Render role. Verify effective access while connected as that role. Provision the independent fence capability only when ready to exercise the handoff. An approved server-side credential path is required for the APK.
4. Deploy the web backend with existing database and Sheets settings and the matching webhook secret. Keep `DISASTER_RECOVERY_ENABLED` unset or `0` through deployment verification. Normal `gunicorn app:app` uses the embedded workers. Verify workers run in the process if Gunicorn preloads the module. Update both bound Apps Script files and check the existing trigger registrations. For properties and payloads see [Backup APK integration contract](BACKUP_INTEGRATION_CONTRACT.md).
5. Enable only after separate approval. Confirm NORMAL with fresh inventory, complete baselines and a drained outbox. Keep historical records. Before rollback, stop and seal any active backup authority, preserve pending jobs, and verify the database mode. The SQL triggers still operate after a web rollback. If disabling the independent fence, revoke or rotate its capability as part of the approved rollback.

## Event day

- Before opening, confirm NORMAL, recent inventory, current Sheets sync and each counter display. The Render workers and Google time triggers run without a laptop or operator starting a worker.
- If Sheets alone fails, use the main counters only while DATABASE_ONLY is allowed. Leave organizer room configuration unchanged during the outage. Check the payment ID before retrying an allotment with an uncertain outcome.
- If Render or Supabase fails, use the backup APK only after the fence, generation and current occupancy have been verified. If any check fails, record arrivals and hold room and key issuance.
- On restoration, freeze backup writes, send the sealed snapshot and journal, then check recovery. Main stays paused until the importer and outbox verify consistency. Preserve failed submissions and resolve conflicts before reopening.

## Verification results

103 test executions passed and one live Google Sheets case was skipped. Counts include inherited DR cases that run twice.

| Suite | Result |
| --- | --- |
| Disaster recovery on isolated PostgreSQL | 26 passed, including a 7,000-registration fenced census, three-counter replay of 200 allotments, split-group verification, stale fence rejection, reconnect wake and RLS rotation |
| Existing hospitality suite | 39 passed |
| Existing PostgreSQL integration | Two passed and one skipped |
| Email, WhatsApp and CSV | 22, seven and seven passed |
| Apps Script in Node | Syntax, discovery transport failure, logical acknowledgement and disabled staff-control checks passed |

In a local run with 7,000 registrations, mocked Sheets and background push disabled, 120 warm requests across three counters used 22 cursor executes and zero foreground Sheets calls per request. Median was 23.71 ms and p95 was 29.02 ms. The audited DR revision recorded 25.11 ms and 31.82 ms under the same benchmark design. Each result is a single local measurement.

## Remaining validation and limitations

- The backup APK source is not available. Contract compatibility, its durable local freeze, managed Render/Supabase outages, Apps Script authorization and protections, and the 15-organizer workflow still need staging drills.
- Journal reconciliation validates a sealed full snapshot. The operation log is retained for audit. Individual journal entry replay and per-operation acceptance are not implemented. Incomplete transfers hold recovery.
- A direct Google Sheets edit can still race an unconditionally issued Sheets update between the read and write. PostgreSQL fencing protects the application writers. The Sheets API and current organizer workflow do not share that fence. This release still requires a staging test of organizer concurrency and an agreed method of preventing direct edits during final replay.
- A lost trigger execution before the Apps Script queue write can still lose an event. Structural replay repairs by discovery, and failed queue entries require review. No independent allocation handoff is possible if Supabase was unavailable before committed occupancy and authority were verified.
- No production deployment, configuration, migrations, or activation were performed.
