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

## Allocation emails

Apply `migrate_allocation_emails.sql` before enabling email. Configure these environment variables on the web service:

| Variable | Purpose |
| --- | --- |
| `SMTP_HOST` | SMTP submission host from your email provider |
| `SMTP_PORT` | Port; defaults to 587 for STARTTLS or 465 for SSL |
| `SMTP_SECURITY` | `starttls` (default) or `ssl` |
| `SMTP_USERNAME` | SMTP login, if required |
| `SMTP_PASSWORD` | SMTP password or provider API key, if required |
| `ALLOCATION_EMAIL_FROM` | Verified sender email address |
| `ALLOCATION_EMAIL_FROM_NAME` | Sender name; defaults to Techfest Hospitality |

When both `SMTP_HOST` and `ALLOCATION_EMAIL_FROM` are present, each successful new room allotment through the desk scanner or mobile app queues one email to the booking lead's `Email` address. The queue entry is committed with the room assignment. A background worker attempts delivery immediately, retries temporary failures with exponential delays, and records `pending`, `sending`, `sent`, or `failed` in `public.allocation_email_outbox`. The Registrations tab displays the latest status. `sent` means the SMTP server accepted the message; it does not prove delivery to the recipient's inbox. Use the email provider's delivery logs and the recipient's message headers for downstream delays.

No real emails are sent until the SMTP settings are configured. If a booking lacks a valid lead email, the allocation still succeeds and no notice is queued. New allocations do not wait for SMTP, and rescanning an already allotted booking does not create another email.

For Resend SMTP, use `SMTP_HOST=smtp.resend.com`, `SMTP_USERNAME=resend`, and a sending API key as `SMTP_PASSWORD`. Set `SMTP_SECURITY=ssl` and `SMTP_PORT=2465` on a Render Free web service: Render blocks outbound ports 25, 465, and 587 on Free, while Resend supports 2465. Use a sender address at a domain verified with the provider. An event with more than 100 lead emails in one day exceeds Resend's current Free daily limit; check the provider plan before the event.

For reliable retries when an idle web service can sleep, run `python -m allocation_emails` as a separate always-running worker with the same `DATABASE_URL` and SMTP variables. The web service still attempts immediate sending after a new allocation; PostgreSQL claims prevent the two processes from taking the same pending job. A sleeping web service by itself cannot retry until it wakes on another request.
