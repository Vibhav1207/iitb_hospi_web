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

### Activation

1. Check that `public.allotment_history`, `public.allotment_logs`, `public.app_settings` and `public.allocation_email_outbox` exist. The existing migrations are `migrate_allotment_history.sql`, `migrate_runtime_tables.sql` and `migrate_allocation_emails.sql`. Apply missing prerequisites before activation. This change needs no additional schema migration. Check for old pending or sending rows before starting a worker.
2. In the chosen [SES region](https://docs.aws.amazon.com/ses/latest/dg/smtp-credentials.html), verify the sender identity, obtain production access for arbitrary recipients, and create regional SMTP credentials. Check both the rolling 24-hour quota and the per-second rate. Allow headroom for other senders, retries and the expected 7,000 recipients. Never store credentials in the repository.
3. Test with a separate database, workbook and a controlled inbox. Configure the **web service** in Render → Environment with the existing `DATABASE_URL`, `SMTP_HOST`, `ALLOCATION_EMAIL_FROM` and `ALLOCATION_EMAIL_WORKER=standalone`. In this mode the web service needs no SMTP password. Save and deploy the updated web service before allowing real scans. Stop older senders before switching versions.
4. Create one always-on Render Background Worker on the same revision. Use the existing requirements and start command `python -m allocation_emails`. Set the same database URL and sender/host on the worker, plus the following worker settings. Replace every placeholder. Use the exact endpoint listed for your region.

```dotenv
DATABASE_URL=<existing PostgreSQL URL>
ALLOCATION_EMAIL_WORKER=standalone
SMTP_HOST=email-smtp.<region>.amazonaws.com
SMTP_PORT=2587
SMTP_SECURITY=starttls
SMTP_USERNAME=<regional SES SMTP username>
SMTP_PASSWORD=<regional SES SMTP password>
ALLOCATION_EMAIL_FROM=<verified sender address>
ALLOCATION_EMAIL_FROM_NAME=Techfest Hospitality
SMTP_MAX_PER_SECOND=1
```

5. Save and deploy. Scan one synthetic leader in staging and check Registrations, worker logs, SES delivery events and the inbox. Rescan and verify only one event. Repeat from Android with another test booking. Monitor the queue before increasing traffic.

Generic SMTP is supported. STARTTLS defaults to port 587. For implicit TLS use `SMTP_SECURITY=ssl` and port 465 or SES port 2465. Both modes verify hostnames and certificates. Authentication runs when a username is set. For Resend use `smtp.resend.com`, username `resend`, a sending key and SSL on 2465. Render Free web services block ports 25, 465 and 587.

The default `embedded` mode starts one poller at web process initialization when the host and sender are set. Configure all worker settings on the web service in that mode. Avoid Gunicorn preload and sleeping instances for embedded delivery. Use `standalone` on every web instance for predictable connection budgeting. Each worker uses at most one separate short-lived PostgreSQL connection at a time. Reserve database capacity for all web pools and Sheets jobs before scaling.

### Delivery and monitoring

Only new successful desk or Android allotments with a valid lead address create an intent. A savepoint protects the queue insert, which reuses registration and room data already loaded by the allotment transaction. On failure a separate bounded savepoint stores the history ID and lead payment ID under an `allocation_email_due:<id>` key in `app_settings`. Audit actions and reporting fields remain unchanged. If both writes fail, a critical log identifies the event for manual review and the allotment can still commit. The worker checks up to 50 markers every five seconds between deliveries. It rebuilds the message from committed Registrations and Allocations, retiring the marker atomically with enqueue or when superseded. It requires no Sheets credentials. Unique event keys prevent duplicate inserts. Disabled or historical bookings are never swept into the queue.

The worker claims committed rows with `SKIP LOCKED`, releases the transaction and checks the current assignment before connecting and again before submission. Resets remove the live log. Transfers create newer history. Superseded jobs are retired with `last_error='superseded'`. Transfers do not send replacement emails. SMTP cannot recall an in-flight submission. A crash after acceptance but before recording success can still produce a duplicate on generic SMTP.

`SMTP_MAX_PER_SECOND` is a positive number, default 1. All workers sharing this database coordinate attempt starts through the `allocation_email_next_send` row in `app_settings`. This is a ceiling on starts, not guaranteed throughput. Keep the same value on all workers. Monitor the [regional daily quota](https://docs.aws.amazon.com/ses/latest/dg/manage-sending-quotas.html) separately. Abandoned claims become eligible after two minutes. Eight failed attempts exhaust retries with delays of 15, 30, 60, 120, 240, 480 and 960 seconds.

Registrations distinguishes configuration, recovery, queue, sending, acceptance and failure. Search worker logs for `accepted by SMTP server`, `retry_seconds`, `recovery pending`, `recovered` and `superseded`. Acceptance does not establish inbox delivery. Monitor SES bounces and delivery events separately.

```sql
SELECT status, count(*), min(created_at) AS oldest
FROM public.allocation_email_outbox GROUP BY status;
SELECT count(*) AS recovery_pending FROM public.app_settings WHERE starts_with(key,'allocation_email_due:');
```

### Pause and rollback

Suspend the standalone worker to pause delivery while continuing to queue. To stop new email intents, remove `SMTP_HOST` on all web instances and deploy. Disable any embedded senders too. If immediate containment is required, deactivate the dedicated SMTP credentials. Preserve the outbox, history and rate row. Review pending, abandoned and failed events before resuming. Keep SMTP disabled if reverting to an earlier application revision because older workers do not check stale assignments or recover missed intents. Resume with the hardened worker after verification.
