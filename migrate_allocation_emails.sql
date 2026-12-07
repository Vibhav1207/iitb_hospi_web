-- Additive migration for allocation notices. Apply before configuring SMTP.
CREATE TABLE IF NOT EXISTS public.allocation_email_outbox (
    id BIGSERIAL PRIMARY KEY,
    event_key VARCHAR(100) NOT NULL UNIQUE,
    payment_id VARCHAR(50) NOT NULL,
    recipient VARCHAR(150) NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMP NOT NULL DEFAULT NOW(),
    locked_at TIMESTAMP NULL,
    sent_at TIMESTAMP NULL,
    last_error TEXT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_allocation_email_due
    ON public.allocation_email_outbox (status, next_attempt_at, id);
