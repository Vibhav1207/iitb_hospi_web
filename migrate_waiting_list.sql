-- Persistent Priority Waiting List & Partial Allotment Migration (AWS PostgreSQL)
-- Safe, idempotent migration compatible with INTEGER and TEXT Room Number schemas.
-- Do NOT execute against production without review and backup.

BEGIN;

CREATE TABLE IF NOT EXISTS public.waiting_list (
    payment_id TEXT PRIMARY KEY,
    leader_email TEXT NOT NULL DEFAULT '',
    leader_name TEXT NOT NULL DEFAULT '',
    team_name TEXT,
    phone TEXT,
    original_males INTEGER NOT NULL CHECK (original_males >= 0),
    original_females INTEGER NOT NULL CHECK (original_females >= 0),
    allotted_males INTEGER NOT NULL DEFAULT 0 CHECK (allotted_males >= 0),
    allotted_females INTEGER NOT NULL DEFAULT 0 CHECK (allotted_females >= 0),
    remaining_males INTEGER NOT NULL DEFAULT 0 CHECK (remaining_males >= 0),
    remaining_females INTEGER NOT NULL DEFAULT 0 CHECK (remaining_females >= 0),
    status TEXT NOT NULL DEFAULT 'WAITING'
        CHECK (status IN ('WAITING', 'PARTIALLY_ALLOTTED', 'FULLY_ALLOTTED')),
    queue_seq BIGINT GENERATED ALWAYS AS IDENTITY,
    queue_priority INTEGER NOT NULL DEFAULT 100,
    source_counter_id INTEGER,
    source_request_id TEXT,
    note TEXT,
    merged_pids_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    allocations_count INTEGER NOT NULL DEFAULT 0 CHECK (allocations_count >= 0),
    last_email_signature TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    CONSTRAINT waiting_list_counts_consistent CHECK (
        allotted_males + remaining_males = original_males
        AND allotted_females + remaining_females = original_females
    )
);

CREATE INDEX IF NOT EXISTS idx_waiting_list_active_fifo
    ON public.waiting_list (queue_priority, queue_seq, created_at)
    WHERE (remaining_males > 0 OR remaining_females > 0);

CREATE INDEX IF NOT EXISTS idx_waiting_list_email
    ON public.waiting_list (LOWER(BTRIM(leader_email)));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hospi_owner') THEN
        EXECUTE 'ALTER TABLE public.waiting_list OWNER TO hospi_owner';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hospi_app') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON public.waiting_list TO hospi_app';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO hospi_app';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = 'waiting_list' AND c.relrowsecurity
    ) AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hospi_app') THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_policies
            WHERE schemaname = 'public' AND tablename = 'waiting_list' AND policyname = 'hospi_backend'
        ) THEN
            EXECUTE 'CREATE POLICY hospi_backend ON public.waiting_list TO hospi_app USING (true) WITH CHECK (true)';
        END IF;
    END IF;
END $$;

COMMIT;
