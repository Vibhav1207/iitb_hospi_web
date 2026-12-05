-- Idempotent migration: creates public.allotment_history to preserve
-- historical room allotment and room-change records.
CREATE TABLE IF NOT EXISTS public.allotment_history (
    id SERIAL PRIMARY KEY,
    payment_id VARCHAR(50) NOT NULL,
    action VARCHAR(32) NOT NULL DEFAULT 'allot',
    rooms_summary TEXT,
    note TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_allotment_history_pid_created
    ON public.allotment_history (payment_id, created_at DESC);
