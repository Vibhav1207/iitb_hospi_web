-- Reviewed additive migration. Apply manually BEFORE deploying the new code.
-- No allocation data is changed. Existing DR tables/receipts remain compatible.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';
CREATE TABLE IF NOT EXISTS public.dr_requests (
 request_id text NOT NULL, endpoint text NOT NULL, fingerprint text NOT NULL,
 payment_id text NOT NULL, committed_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(endpoint,request_id)
);
ALTER TABLE public.dr_requests ADD COLUMN IF NOT EXISTS response jsonb;
CREATE TABLE IF NOT EXISTS public.allocation_requests (
 request_id text PRIMARY KEY,
 owner text NOT NULL,
 endpoint text NOT NULL,
 fingerprint text NOT NULL,
 payment_id text NOT NULL DEFAULT '',
 counter_id integer,
 state text NOT NULL CHECK (state IN ('PROCESSING','COMMITTED','FAILED','UNKNOWN')),
 generation integer NOT NULL DEFAULT 0,
 result jsonb,
 failure text,
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now()
);
-- Prevent new desk UUIDs bypassing a preserved unresolved booking.
CREATE UNIQUE INDEX IF NOT EXISTS allocation_requests_active_booking
 ON public.allocation_requests(payment_id)
 WHERE endpoint='scan' AND payment_id<>'' AND state IN ('PROCESSING','UNKNOWN');
CREATE TABLE IF NOT EXISTS public.allocation_counter_intents (
 counter_id integer PRIMARY KEY CHECK (counter_id BETWEEN 1 AND 3),
 request_id text
);
-- Additive upgrade for both first-time installs and the earlier local draft.
ALTER TABLE public.allocation_counter_intents ADD COLUMN IF NOT EXISTS revision bigint NOT NULL DEFAULT 0;
ALTER TABLE public.allocation_counter_intents ADD COLUMN IF NOT EXISTS published_version bigint;
CREATE INDEX IF NOT EXISTS allocation_requests_owner_updated
 ON public.allocation_requests(owner,updated_at);
-- Same deny-by-default policy as the existing dr_requests table: backend DB
-- role must own/bypass RLS; public Supabase client roles must not read receipts.
ALTER TABLE public.allocation_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.allocation_counter_intents ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.allocation_requests,public.allocation_counter_intents FROM PUBLIC;
COMMIT;
