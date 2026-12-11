# Rollback

## Before AWS accepts writes

Stop AWS web/notification workers and verify no writes or in-flight jobs. Restore recorded traffic/webhook routing and old normal-writer configuration in approved window. Restore old DR controls only by separately reviewed source procedure. Enable exactly one writer stack.

## After AWS accepts writes

Freeze writes and manual Sheet edits; contain notification senders and reconcile accepted messages. Capture immutable AWS database/archive/catalog/logs. Preserve receipts, settings, merges, transfers, registrations, outboxes, watermarks and bulk progress.

Reconcile ALL AWS commits into the authoritative rollback database using a reviewed full restore or event-specific reconciliation. Never blindly replay POSTs, splice allocation rows or overwrite newer workbook edits. Validate occupancy, counts, receipts/owners and Sheet state before switching routing. DNS reversal alone loses committed allocations. If reconciliation is not ready, remain in maintenance and recover AWS rather than reopen stale source data.

No reset/down migration; preserve additive schema and request tombstones throughout event/retry window.
