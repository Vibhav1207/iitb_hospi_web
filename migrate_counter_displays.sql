-- Additive, idempotent migration for Independent Allotment Counters (1, 2, 3) live display state.
-- Safe to run multiple times on Supabase PostgreSQL.

CREATE TABLE IF NOT EXISTS public.counter_displays (
    counter_id INTEGER PRIMARY KEY CHECK (counter_id IN (1, 2, 3)),
    state TEXT NOT NULL DEFAULT 'WAITING' CHECK (state IN ('WAITING', 'ALLOTTED')),
    payment_id TEXT,
    payload_json TEXT,
    version BIGINT NOT NULL DEFAULT 1,
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

INSERT INTO public.counter_displays (counter_id, state, version)
VALUES (1, 'WAITING', 1), (2, 'WAITING', 1), (3, 'WAITING', 1)
ON CONFLICT (counter_id) DO NOTHING;
