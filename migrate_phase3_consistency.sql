-- Phase 3 Migration: Room Freezing, Config Versioning, Webhook Replay Protection, Outbox Seq
-- Local migration file only; do NOT run against production without approval.

ALTER TABLE public.rooms
    ADD COLUMN IF NOT EXISTS edit_frozen BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE public.rooms
    ADD COLUMN IF NOT EXISTS config_version INT NOT NULL DEFAULT 1;

ALTER TABLE public.rooms
    ADD COLUMN IF NOT EXISTS last_config_source VARCHAR(16) NOT NULL DEFAULT 'sheet';

ALTER TABLE public.rooms
    ADD COLUMN IF NOT EXISTS sheet_updated_at TIMESTAMP NULL;

CREATE TABLE IF NOT EXISTS public.webhook_nonces (
    nonce VARCHAR(128) PRIMARY KEY,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_webhook_nonces_expires
    ON public.webhook_nonces (expires_at);

INSERT INTO public.sync_state (key, version)
VALUES ('rooms_config', 1), ('outbox_seq', 1)
ON CONFLICT (key) DO NOTHING;
