-- Additive, idempotent migration for bidirectional manual allocation transfers
-- from the master Google Sheets Allocations worksheet.
-- Safe to run on Supabase PostgreSQL; creates no new spreadsheet and no data.
--
-- sync_watermarks stores the newest edited_at_ms already committed from a
-- worksheet webhook so delayed/out-of-order Apps Script deliveries cannot
-- revert a newer manual transfer.

-- Required by the transfer audit trail; also created by migrate_allotment_history.sql.
CREATE TABLE IF NOT EXISTS public.allotment_history (
    id SERIAL PRIMARY KEY,
    payment_id VARCHAR(50) NOT NULL,
    action VARCHAR(32) NOT NULL DEFAULT 'allot',
    rooms_summary TEXT,
    note TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.sync_watermarks (
    key VARCHAR(64) PRIMARY KEY,
    value BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

INSERT INTO public.sync_watermarks (key, value)
VALUES ('alloc_sheet_edited_ms', 0)
ON CONFLICT (key) DO NOTHING;

-- Transfer history is written per participant (action = 'sheet_transfer').
CREATE INDEX IF NOT EXISTS idx_allotment_history_action_created
    ON public.allotment_history (action, created_at DESC);

-- Existing per-member indexes cover the re-read/lookup paths used by a transfer.
-- These are no-ops when the columns were already indexed by
-- migrate_performance_indexes.sql.
CREATE INDEX IF NOT EXISTS idx_rooms_hostel_room_type
    ON public.rooms ("Hostel Name", "Room Number", "Hostel Type");
