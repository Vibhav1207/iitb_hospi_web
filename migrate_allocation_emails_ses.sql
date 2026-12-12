-- Additive, non-destructive migration from legacy SMTP outbox to AWS SES v2.
-- Preserves all historical rows (tagged provider='smtp') and prevents automatic
-- resending of historical pending/failed SMTP jobs by the SES worker.
BEGIN;

ALTER TABLE public.allocation_email_outbox
    ALTER COLUMN status TYPE VARCHAR(32);

DO $$
DECLARE
    c record;
BEGIN
    FOR c IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.allocation_email_outbox'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%status%'
    LOOP
        EXECUTE format('ALTER TABLE public.allocation_email_outbox DROP CONSTRAINT %I', c.conname);
    END LOOP;
END $$;

ALTER TABLE public.allocation_email_outbox
    ADD CONSTRAINT allocation_email_outbox_status_check
    CHECK (status IN (
        'pending',
        'sending',
        'sent',
        'failed',
        'uncertain',
        'skipped_missing_email',
        'skipped_invalid_email',
        'superseded',
        'delivered',
        'bounced'
    ));

ALTER TABLE public.allocation_email_outbox
    ADD COLUMN IF NOT EXISTS provider VARCHAR(16) NOT NULL DEFAULT 'smtp';

ALTER TABLE public.allocation_email_outbox
    ALTER COLUMN provider SET DEFAULT 'ses';

ALTER TABLE public.allocation_email_outbox
    ADD COLUMN IF NOT EXISTS payload_json JSONB NULL,
    ADD COLUMN IF NOT EXISTS ses_message_id TEXT NULL,
    ADD COLUMN IF NOT EXISTS last_attempt_at TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS delivery_event TEXT NULL,
    ADD COLUMN IF NOT EXISTS delivery_event_at TIMESTAMPTZ NULL;

CREATE INDEX IF NOT EXISTS idx_allocation_email_ses_due
    ON public.allocation_email_outbox (provider, status, next_attempt_at, id);

COMMIT;
