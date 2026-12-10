# iitb_hospi_web

## Google Sheets synchronization

| Environment variable | Default (seconds) | Controls |
| --- | ---: | --- |
| `SHEET_SYNC_INTERVAL` | 8 | Ordinary page-triggered reconciliation and non-forced hostel discovery |
| `STATS_SYNC_INTERVAL` | 45 | Dashboard backup reconciliation |

Explicit environment values override the defaults. These intervals apply to background reconciliation. Signed edit webhooks, forced discovery, manual synchronization and the post-commit outbox wake-up run independently of these timers. Room validation keeps its 3-second freshness check and 8-second wait budget. Website and live display polling remain at 2.5 seconds and 750 milliseconds respectively.

### Deployment and rollback

1. Record the current release and both interval settings, including whether either is unset. An explicit Render value of `SHEET_SYNC_INTERVAL=4` overrides the new default until updated.
2. Complete the isolated live integration checks below. In an approved rollout, use `SHEET_SYNC_INTERVAL=8` and `STATS_SYNC_INTERVAL=45`. Keep the existing database, workbook, service account and webhook configuration. This interval change requires no SQL migration, Apps Script update or Android rebuild.
3. Check request volume at the service-account and project levels, HTTP 429s, outbox backlog, allotment responses and display updates after rollout.
4. To roll back, restore the recorded release and environment values together. With the approved release still running, setting `SHEET_SYNC_INTERVAL=4` restores both ordinary fallback intervals. Preserve the database and persistent outbox.

### Isolated live integration checklist

- Use a test database and a separate Google workbook with synthetic data and a dedicated test service account. Point the workbook's installable edit and change triggers at the test backend using matching webhook secrets.
- Exercise three staggered counters and live displays with Dashboard, Rooms, Hostels and Settings open. Include an organizer edit burst, a merge and a manual room transfer.
- Time an edit through webhook delivery, database commit and website visibility. Verify freeze acknowledgement follows commit, a frozen room stays unavailable, and valid unfreeze restores availability. Verify a forced new-tab discovery while ordinary discovery is throttled.
- Time committed allotments through the Allocations update, registration and room highlighting, Allotted Rooms and the live display. Verify the allotment response completes while a blocked outgoing Sheet write is still pending.
- Exercise recovery from a missed webhook and a transient Sheets failure. Confirm current occupancy and manual edits survive retries. Record average and peak API reads and writes, any 429s, and end-to-end latency. Compare healthy-network results with the approximately five-second goal.

## Registration CSV import

Sign in as an administrator at `/desk`, open **Registrations**, and use **Download CSV template** or upload a UTF-8 CSV directly. The required columns are `Payment ID`, `Name`, `Total Males`, and `Total Females`. Optional columns are `Email`, `Team Name`, `Phone`, `Ticket Type`, `Amount`, `Status`, and `Registered At`. Each row is one booking; the male and female counts are the number of people in that booking. Every booking needs a unique Payment ID and at least one person.

The upload validates the entire file before saving. It adds new bookings and updates existing bookings with the same Payment ID. Bookings omitted from a later file remain in the database. QR generation and merge state are managed by the server and cannot be changed by CSV. Male/female counts of an allotted booking cannot be changed through an upload.

After the first successful upload, PostgreSQL becomes the registration source. Subsequent Google Sheets pulls and webhooks skip registration rows, and pushes do not create or update a Registrations tab. Room and allotment Sheet sync continues. This source setting is stored in `public.app_settings`; existing installations should run `migrate_runtime_tables.sql` before enabling the feature.

## Allocation emails on Render

### Gmail configuration

Reuse the existing outbox; no new schema migration is required. Before activation check/apply missing prerequisites: `migrate_allotment_history.sql`, `migrate_runtime_tables.sql`, and `migrate_allocation_emails.sql`. Review old pending/sending rows before starting delivery. Do not run migrations on production without approval.

In Render Environment, set these on the web service and worker:

```dotenv
SMTP_ENABLED=true
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_FROM_EMAIL=<Gmail sender address>
SMTP_FROM_NAME=Techfest Hospitality
ALLOCATION_EMAIL_WORKER=standalone
SMTP_TEST_MODE=true
SMTP_TEST_INBOX=<controlled staging inbox>
LOAD_TEST_MODE=false
SMTP_MAX_PER_SECOND=1
SMTP_MAX_PER_DAY=400
HOSPITALITY_CONTACT=<approved hospitality phone and/or email>
```

Set `DATABASE_URL` to the existing backend database on both services. On the worker only, set `SMTP_USERNAME` to the Gmail address and `SMTP_PASSWORD` to a Google App Password (not the account password). Create an always-on Render Background Worker using `pip install -r requirements.txt` and start command `python -m allocation_emails`. Use one worker. Keep secrets out of frontend settings, source control and logs. Google requires [2-Step Verification for App Passwords](https://support.google.com/accounts/answer/185833); some managed accounts disallow them. Use the authenticated Gmail address or an authorized sending alias for the From address. Gmail always uses verified STARTTLS on port 587 in this implementation.

Render [blocks SMTP port 587 on Free web services](https://render.com/articles/can-i-send-email-over-smtp-from-render). Use a paid worker/service with outbound SMTP support. The web service queues only and needs no SMTP password with `standalone`. Embedded mode is available for local use by setting `ALLOCATION_EMAIL_WORKER=embedded` and configuring credentials on that process.

First test against an isolated staging database and controlled inbox. With an authenticated administrator session, POST `/api/admin/email/test` with JSON `{"recipient":"you@example.com","idempotency_key":"smtp-test-001"}`. It queues a synthetic sample and returns HTTP 202; retry the same key to avoid duplicate jobs. Operators and public callers are denied. Inspect outbox status and both HTML and plain-text versions in the inbox. The endpoint never calls SMTP. Use a new key for each intentional test.

`SMTP_TEST_MODE=true` redirects every delivery, including old queued jobs and admin tests, to `SMTP_TEST_INBOX`; a missing/invalid inbox fails closed. No original recipient is added to headers. This mode still sends actual mail to the test inbox and includes allocation data: use synthetic staging data. After approval, turn test mode off on the worker for participant delivery. `SMTP_ENABLED` defaults false. Legacy sender variables `ALLOCATION_EMAIL_FROM` and `ALLOCATION_EMAIL_FROM_NAME` are fallback aliases; explicit enablement is now mandatory.

For load tests set **both** `LOAD_TEST_MODE=true` and `SMTP_ENABLED=false` on every web process and worker before starting the test. Both enqueue and transport enforce the load-test guard; queued jobs remain for later review. No automatic detection of an external load generator is possible. Never point a load test at production.

Gmail is unsuitable for sending 7,000 confirmations in one day from one account. Personal Gmail has [daily sending limits](https://support.google.com/mail/answer/22839); [Workspace limits](https://support.google.com/a/answer/166852) differ and can change. This worker defaults to a conservative 400-attempt budget per rolling 24 hours, counting retries and admin tests. It sums lifetime attempts for recently updated jobs, so retries can conservatively defer delivery longer than 24 hours. Keep outbox rows for at least 24 hours, use a dedicated account, and reserve headroom for other senders. Pending jobs wait when the budget is exhausted. Set the same limits on all instances; only raise the budget after verifying the account's quota. Gmail throttling still uses bounded retries and can exhaust them during prolonged restrictions.

### Delivery and monitoring

Only new successful desk or Android allotments with a valid lead address create an intent. A savepoint protects the queue insert, which reuses registration and room data already loaded by the allotment transaction. On failure a separate bounded savepoint stores the history ID and lead payment ID under an `allocation_email_due:<id>` key in `app_settings`. Audit actions and reporting fields remain unchanged. If both writes fail, a critical log identifies the event for manual review and the allotment can still commit. The worker checks up to 50 markers every five seconds between deliveries. It rebuilds the message from committed Registrations and Allocations, retiring the marker atomically with enqueue or when superseded. It requires no Sheets credentials. Unique event keys prevent duplicate inserts. Disabled or historical bookings are never swept into the queue.

The worker claims committed rows with `SKIP LOCKED`, releases the transaction and checks the current assignment before connecting and again before submission. Resets remove the live log. Transfers create newer history. Superseded jobs are retired with `last_error='superseded'`. Transfers do not send replacement emails. SMTP cannot recall an in-flight submission. A crash after acceptance but before recording success can still produce a duplicate on generic SMTP.

`SMTP_MAX_PER_SECOND` is a positive number, default 1. All workers sharing this database coordinate attempt starts through the `allocation_email_next_send` row in `app_settings`. This is a ceiling on starts, not guaranteed throughput. Keep the same value on all workers. A shared sending lease permits one active SMTP job across processes; expired leases recover after two minutes. Monitor the Gmail account quota separately. Abandoned claims become eligible after two minutes. Eight failed attempts exhaust retries with delays of 15, 30, 60, 120, 240, 480 and 960 seconds.

Registrations distinguishes configuration, recovery, queue, sending, acceptance and failure. Search worker logs for `accepted by SMTP server`, `retry_seconds`, `recovery pending`, `recovered` and `superseded`. Acceptance does not establish inbox delivery. Monitor the sender inbox for bounces separately.

```sql
SELECT status, count(*), min(created_at) AS oldest
FROM public.allocation_email_outbox GROUP BY status;
SELECT count(*) AS recovery_pending FROM public.app_settings WHERE starts_with(key,'allocation_email_due:');
```

### Pause and rollback

Suspend the standalone worker to pause delivery while continuing to queue. To stop new email intents, set `SMTP_ENABLED=false` on all web instances and workers and deploy. Disable any embedded senders too. If immediate containment is required, deactivate the dedicated SMTP credentials. Preserve the outbox, history and rate row. Review pending, abandoned and failed events before resuming. Keep SMTP disabled if reverting to an earlier application revision because older workers do not check stale assignments or recover missed intents. Resume with the hardened worker after verification.

### Local SMTP regression checks

Run `python -m unittest discover -s tests -p test_allocation_emails.py -v` for MIME, Gmail TLS/authentication, test-inbox redirection, load-test guards, admin authorization/idempotent enqueue and queue budget/lease checks. SMTP is mocked. Database cases require the existing isolated `HOSPI_TEST_DATABASE_URL` ending in `dbname=hospi_pr_test`; they truncate test tables. Never use production credentials. No database cases were run for this change because that isolated database was unavailable.

Validation on 2026-12-11: 65 tests passed, 31 skipped across the email, hospitality, WhatsApp, bulk-allot, bulk-planning, registration CSV, disaster recovery and real integration modules. Compile checks and `git diff --check` passed. Modules were run separately: combined discovery loads incompatible real-driver and SQLite shims. For the hospitality suite, disable the installed real connection pool in the test interpreter so its existing SQLite shim is used:

```powershell
python -c "import sys,unittest; sys.modules['psycopg_pool']=None; result=unittest.TextTestRunner().run(unittest.defaultTestLoader.discover('tests',pattern='test_hospitality_suite.py')); sys.exit(not result.wasSuccessful())"
```

Real Gmail acceptance, inbox rendering on devices, and PostgreSQL concurrency/restart behavior still require an isolated staging run. SMTP has no exactly-once guarantee: stable Message-ID and unique outbox keys reduce duplicates, but acceptance followed by a crash before recording `sent` can resend. A process stalled beyond the two-minute sending lease can overlap a reclaimed worker; use one worker and investigate stalled jobs before restarting. No production changes, push, or deployment were performed.
