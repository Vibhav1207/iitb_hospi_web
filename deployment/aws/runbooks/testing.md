# Verification and staging acceptance

## Executed local checks

Run `python deployment/aws/scripts/run-safe-tests.py`. It allows only OS environment essentials, removes integration credentials, disables startup integrations, blocks socket connections, and runs modules separately because the SQLite shim conflicts with real-driver imports. SMTP functions are tested with mocks, never actual delivery. Test-local LOAD_TEST_MODE overrides exercise both guards and mocked send paths.

Latest local run: 101 test entries, 50 passed, 31 skipped, 19 failures and one import error. Six new AWS tests pass. Full results and limitations are in ../REPORT.md. Earlier email errors were caused by clear=True test environments removing Windows SystemRoot; test fixture now preserves OS directory variables only. Verified real SSL contexts still require hostname/certificate validation.

`--baseline` runs the hospitality suite with committed HEAD source loaded IN MEMORY, without reset/checkout or file changes. It provides a comparison for existing fixture incompatibilities, not a claim that the suite passes.

Python syntax and git diff --check pass. No PostgreSQL client/server or Nginx is available, WSL has no installed distribution, and Gunicorn fails on Windows because fcntl is unavailable. No database initialization, live integrations, actual request recovery or 15-operator measurements were executed.

## Ubuntu configuration checks

After approval, on isolated Ubuntu staging only:

```bash
cd /opt/hospitality/app
find deployment/aws/scripts -name '*.sh' -exec bash -n {} \;
/opt/hospitality/venv/bin/python deployment/aws/scripts/run-safe-tests.py
sudo systemd-analyze verify /etc/systemd/system/hospitality-web.service /etc/systemd/system/hospitality-email.service /etc/systemd/system/hospitality-whatsapp.service
sudo nginx -t
```

Run required database initialization/RLS tests separately. Use NEW disposable hospi_aws_test, owned by hospi_owner, not hospi. Create it interactively as administrator and apply initialize.sql/grants.sql there; grants.sql's CONNECT line names hospi, so explicitly grant CONNECT on hospi_aws_test to hospi_app. Do not drop/reset any existing database. Effective app role must insert/update/query synthetic core/outbox/history/receipt/bulk rows, use sequences and read RLS rows; it must NOT create schema objects, assume owner, bypass RLS or invoke dr_prepare_manual.

## Fifteen-session benchmark

Use private env setup for AWS_TEST_DATABASE_URL pointing ONLY to loopback hospi_aws_test. The benchmark starts its own Gunicorn on a refused-if-occupied loopback port; no inherited Google/notification secrets reach it. It requires an empty initialized database, inserts synthetic data and leaves it for inspection. No cleanup/drop/reset SQL is executed.

```bash
/opt/hospitality/venv/bin/python deployment/aws/scripts/concurrency-test.py
```

It runs 15 barrier-synchronized authenticated sessions, allocates mixed-gender groups, checks receipts and replays the same UUIDs (simulated discarded response), verifies exact per-booking/gender counts and capacity, and confirms disabled outboxes stay empty. It reports mean/median/P95/max latency, error rate, peak DB connections and sampled lock waiters. P95 uses nearest rank (maximum for 15 samples); connection counts include observer. Report monitor failure as unknown, never zero. It is not a comprehensive bulk/transfer/Sheets or genuine packet-loss test.

## Functional and failure acceptance matrix

On an isolated workbook with synthetic credentials/data, verify:

| Area | Required scenarios |
|---|---|
| Auth/browser | Admin, three counters, logout/revocation, rate limit, display-only token isolation; cookie continuity over TLS; Android localhost origins/preflight |
| Allocation | Singles/groups, both genders, fill order, insufficient/zero/negative counts, ready/locked/cleaning/frozen rooms, exact capacity; simultaneous distinct and duplicate bookings |
| Recovery | Same UUID concurrent requests and conflicting owner/payload, status/park, refresh/storage restoration; lost response after commit, pre-commit crash, old client without UUID, stale display intent/version |
| Records | CSV validate/download/upload, source switch, manual correction, merge/subgroups, transfer atomicity, history/dashboard/availability/ETag |
| Bulk | Two simultaneous start/control/status calls, one dispatcher, one history per assignment, exact progress, pause/resume/cancel, restart between commit and progress update |
| Sheets | Signed edit/change webhook, replay nonce, old timestamp, freeze/unfreeze, new hostel discovery, allocation-time freshness, manual transfer, outbox stale claims, missed webhook, 429/timeouts, restart retry |
| Notifications | Mock SMTP/Meta only; unique event key, shared rate/lease, retry/stale assignment, load-test guard, pending/sending restart recovery; external JSON API deferred |
| Process/DB | Stop/start with parked request, terminate worker before/after commit, restart PostgreSQL, verify pool reconnection/session-lock release, verify queued bulk/outbox resume |
| DR off | No panel/poller/RPC credentials; endpoints fail before external/DB actions; restored NORMAL triggers allow CRUD/transfer/Sheet writes; non-NORMAL startup refuses |

For process/database restart checks use staging systemctl stop/start only after preserving evidence; never infer failure solely from elapsed time. Genuine lost HTTP response requires an isolated controlled proxy fault; replay benchmark alone does not prove it. Review graceful shutdown with active daemon threads and expired session locks.

Record source/target catalog comparison, average/P95 latency with Sheets enabled, all 15 operators plus live-display polling, actual EC2 CPU/RAM, connection/lock usage and Sheets quota. Agree acceptable limits with organizers before go-live. Four threads queue excess requests; no claim of 15-way execution or five-second latency is made. Do not increase workers. Tune threads/pool only after successful measured runs.
