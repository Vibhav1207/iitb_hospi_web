-- Additive, idempotent migration required by the SES allocation email worker.
-- Nullable by design: existing queued SMTP rows remain unchanged and claimable.
BEGIN;

ALTER TABLE public.allocation_email_outbox
    ADD COLUMN IF NOT EXISTS provider_message_id TEXT;

COMMIT;
