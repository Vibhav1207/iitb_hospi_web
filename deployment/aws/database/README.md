# Database status

Repository baseline prepared, PostgreSQL execution unverified. Production equivalence is BLOCKED pending approved export. Follow schema-export-instructions.md then restore-instructions.md.

inspect.sql and validation.sql are read-only. initialize.sql is empty-target additive DDL, not a production restore. grants.sql applies only to an approved target. No resets, drops or fabricated legacy definitions are included.

Keep receipt tombstones, pending outboxes and recovery tables. All five DR functions and three trigger families remain. Reintroduce DR after the event only with a tested independent control plane, reviewed grants, normal authority reconciliation, fresh inventory verification and approved Apps Script configuration. Allocation-request recovery remains enabled independently.
