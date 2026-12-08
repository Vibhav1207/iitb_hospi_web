-- Additive migration for WhatsApp allocation notices. Apply before configuring WhatsApp Cloud API.
CREATE TABLE IF NOT EXISTS public.allocation_whatsapp_outbox (
    id BIGSERIAL PRIMARY KEY,
    event_key VARCHAR(100) NOT NULL UNIQUE,
    payment_id VARCHAR(50) NOT NULL,
    recipient VARCHAR(32) NOT NULL,
    template_name VARCHAR(128) NOT NULL,
    payload_json TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMP NOT NULL DEFAULT NOW(),
    locked_at TIMESTAMP NULL,
    sent_at TIMESTAMP NULL,
    last_error TEXT NULL,
    provider_message_id VARCHAR(128) NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_allocation_whatsapp_due
    ON public.allocation_whatsapp_outbox (status, next_attempt_at, id);
