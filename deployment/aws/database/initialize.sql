\set ON_ERROR_STOP on
-- Run only against an EMPTY target, as hospi_owner, from this script location.
\ir core-schema.sql
\ir ../../../migrate_runtime_tables.sql
\ir ../../../migrate_allotment_history.sql
\ir ../../../migrate_outbox_and_sync_state.sql
\ir ../../../migrate_phase3_consistency.sql
\ir ../../../migrate_allocation_transfer.sql
\ir ../../../migrate_counter_displays.sql
\ir ../../../migrate_allocation_emails.sql
\ir ../../../migrate_allocation_emails_ses.sql
\ir ../../../migrate_allocation_whatsapp.sql
\ir bulk-portable.sql
\ir ../../../migrate_disaster_recovery.sql
\ir ../../../migrate_allocation_receipts.sql
\ir ../../../migrate_performance_indexes.sql
