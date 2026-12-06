-- Explicit, additive, idempotent migration for runtime tables
-- previously created on demand in app.py / sheets_sync.py.
-- Safe to run on live Supabase PostgreSQL.

CREATE TABLE IF NOT EXISTS public.allotment_logs (
    id SERIAL PRIMARY KEY,
    payment_id VARCHAR(50) NOT NULL UNIQUE,
    group_name VARCHAR(150),
    leader_name VARCHAR(150),
    email VARCHAR(150),
    total_males INT NOT NULL DEFAULT 0,
    total_females INT NOT NULL DEFAULT 0,
    merged_members TEXT,
    rooms_summary TEXT,
    note TEXT,
    allotted_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.app_settings (
    key VARCHAR(64) PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);
