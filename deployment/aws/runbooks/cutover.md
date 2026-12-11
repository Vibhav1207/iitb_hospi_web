# Cutover — separate approval required

1. Pass Ubuntu schema/RLS, concurrency, restart, Sheets and Android tests; record measured resource and latency acceptance thresholds with organizers.
2. Review deployed schema differences. Preserve signing key/origin. Check Android base URL; hardcoded Render hostname requires a new APK or approved compatibility bridge. A Render-owned onrender.com hostname cannot simply be repointed.
3. Privately record old release/config/property values. Pause allocation activity and manual Sheet edits; stop every old writer and notification sender. Drain UUID operations, bulk jobs and outboxes; reconcile sending leases. A timeout is not rollback proof.
4. Reconcile source manual recovery sessions and authority to NORMAL through its approved existing workflow BEFORE snapshot. Confirm spreadsheet manual phase is closed.
5. Capture final consistent archive/catalog/validation output; transfer securely, verify checksum. Keep source intact. Stop target writers, restore pre-data/data/post-data, apply reviewed target grants and compare catalogs/counts/sequences/occupancy.
6. At cutover ONLY, disable bound Apps Script DR monitor trigger/manual recovery capability so it cannot invoke old Supabase RPC. Old DR onEdit hooks can intercept normal edits if manual phase remains open: verify closed state. Preserve source scripts/properties for future reintroduction. No such production change is made during local preparation.
7. Switch API traffic and normal Apps Script WEBHOOK_URL to https://DOMAIN/api/webhooks/sheets-edit. Preserve matching HMAC secret, normal edit/change triggers and tab names. Stop old outgoing Sheet writers; never run separate DB writer stacks on one workbook.
8. Start only AWS web, DR=0. Verify login, roles/counters, camera, lookup, recovery receipts, cleaning/freeze/password changes, CSV source setting, transfers and live displays.
9. Enable notifications progressively after stale/pending/sending review. External acceptance can precede job recording. JSON email API remains pending until its real contract is supplied.
10. Monitor errors, pool/lock waits, Sheets quotas/429s, outbox age, display latency and CPU/RAM/disk. Keep rollback decision-maker present until organizer acceptance.
