-- Phase 2 Migration: Durable Transactional Outbox & Exact ETag Sync State
-- Safe to run on live Supabase PostgreSQL; additive and idempotent.
-- Do NOT drop sheet_sync_outbox on rollback so pending jobs are preserved.

CREATE TABLE IF NOT EXISTS public.sync_state (
    key VARCHAR(64) PRIMARY KEY,
    version INT NOT NULL DEFAULT 1,
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

INSERT INTO public.sync_state (key, version)
VALUES ('allotments', 1)
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS public.sheet_sync_outbox (
    id SERIAL PRIMARY KEY,
    job_key VARCHAR(120) NOT NULL,
    kind VARCHAR(32) NOT NULL,
    payload TEXT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    next_run_at TIMESTAMP NOT NULL DEFAULT NOW(),
    locked_at TIMESTAMP NULL,
    worker_id VARCHAR(64) NULL,
    claim_token VARCHAR(64) NULL,
    last_error TEXT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_outbox_claim
    ON public.sheet_sync_outbox (status, next_run_at, id);

-- Safely migrate any existing pending jobs from legacy sheet_sync_queue
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'sheet_sync_queue'
    ) THEN
        INSERT INTO public.sheet_sync_outbox (job_key, kind, payload, status, attempts, last_error, created_at, updated_at)
        SELECT kind, kind, payload, 'pending', COALESCE(attempts, 1), last_error, COALESCE(created_at, NOW()), NOW()
        FROM public.sheet_sync_queue
        WHERE NOT EXISTS (
            SELECT 1 FROM public.sheet_sync_outbox o
            WHERE o.job_key = sheet_sync_queue.kind AND o.status = 'pending'
        );
    END IF;
END $$;
