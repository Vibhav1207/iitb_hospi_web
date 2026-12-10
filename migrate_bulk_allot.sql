-- Additive, idempotent schema for administrator-driven bulk allotment.
BEGIN;

CREATE TABLE IF NOT EXISTS public.bulk_allot_jobs (
    id UUID PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL CHECK (mode IN ('standard', 'simple')),
    notifications TEXT NOT NULL DEFAULT 'deferred'
        CHECK (notifications IN ('immediate', 'deferred')),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'paused', 'completed', 'cancelled', 'failed')),
    total_groups INTEGER NOT NULL DEFAULT 0,
    processed_groups INTEGER NOT NULL DEFAULT 0,
    allocated_groups INTEGER NOT NULL DEFAULT 0,
    allocated_participants INTEGER NOT NULL DEFAULT 0,
    capacity_groups INTEGER NOT NULL DEFAULT 0,
    invalid_groups INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    actor TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS bulk_allot_one_active
    ON public.bulk_allot_jobs ((TRUE))
    WHERE status IN ('queued', 'running', 'paused');

CREATE TABLE IF NOT EXISTS public.bulk_allot_items (
    job_id UUID NOT NULL REFERENCES public.bulk_allot_jobs(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    payment_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'allocated', 'capacity', 'invalid', 'failed', 'existing')),
    participants INTEGER NOT NULL DEFAULT 0,
    history_id BIGINT,
    error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (job_id, payment_id),
    UNIQUE (job_id, ordinal)
);

CREATE INDEX IF NOT EXISTS bulk_allot_items_pending
    ON public.bulk_allot_items (job_id, ordinal) WHERE status = 'pending';

-- These tables are backend-owned. Supabase client roles must not access them
-- directly; the authenticated backend connection remains the only writer.
ALTER TABLE public.bulk_allot_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.bulk_allot_items ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.bulk_allot_jobs, public.bulk_allot_items FROM anon, authenticated;

COMMIT;
