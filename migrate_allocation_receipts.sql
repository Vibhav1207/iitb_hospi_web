-- Apply before deploying; do not execute against production without approval.
CREATE TABLE IF NOT EXISTS public.dr_requests (
 request_id text NOT NULL, endpoint text NOT NULL, fingerprint text NOT NULL,
 payment_id text NOT NULL, committed_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(endpoint,request_id)
);
ALTER TABLE public.dr_requests ADD COLUMN IF NOT EXISTS response jsonb;
