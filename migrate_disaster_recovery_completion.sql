-- Disaster recovery completion: B1 capability provisioning, B2 extended outage,
-- B3 local emergency journal, B4 webhook operation ids, B6 role compatibility.
-- Additive and idempotent. Run after migrate_disaster_recovery.sql.
BEGIN;

-- B2: PostgreSQL becomes the authoritative inventory during an authorized
-- DATABASE_ONLY window. extended_until bounds the whole window.
ALTER TABLE public.dr_control ADD COLUMN IF NOT EXISTS inventory_source text NOT NULL DEFAULT 'sheets';
ALTER TABLE public.dr_control ADD COLUMN IF NOT EXISTS extended_until timestamptz;
ALTER TABLE public.dr_control ADD COLUMN IF NOT EXISTS inventory_verified_by text;
ALTER TABLE public.dr_control DROP CONSTRAINT IF EXISTS dr_control_inventory_source_check;
ALTER TABLE public.dr_control ADD CONSTRAINT dr_control_inventory_source_check
    CHECK (inventory_source IN ('sheets','database'));

-- B1: capability provisioning marker. Only the hash is stored.
ALTER TABLE public.dr_monitor ADD COLUMN IF NOT EXISTS capability_set_at timestamptz;

-- B4: durable webhook operation ids for idempotent replay.
CREATE TABLE IF NOT EXISTS public.dr_webhook_operations (
    operation_id text PRIMARY KEY,
    tab text,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE public.dr_webhook_operations ENABLE ROW LEVEL SECURITY;

-- B3: local emergency journal received from Apps Script while Supabase was down.
CREATE TABLE IF NOT EXISTS public.dr_local_emergency (
    id bigserial PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    base jsonb,
    rows jsonb NOT NULL,
    journal jsonb,
    applied integer NOT NULL DEFAULT 0,
    conflicts jsonb
);
ALTER TABLE public.dr_local_emergency ENABLE ROW LEVEL SECURITY;

-- B2: the write fence accepts a verified extended window.
CREATE OR REPLACE FUNCTION public.dr_guard_write() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s public.dr_control;
BEGIN
    SELECT * INTO STRICT s FROM public.dr_control WHERE singleton FOR SHARE;
    IF s.mode = 'NORMAL' THEN RETURN NULL; END IF;
    IF s.mode IN ('MANUAL_SHEETS','RECOVERING','DATABASE_ONLY') AND TG_TABLE_NAME = 'allocations'
       AND current_setting('hospi.dr_import',true) = s.generation::text THEN RETURN NULL; END IF;
    IF s.mode = 'DATABASE_ONLY' AND TG_TABLE_NAME IN ('registrations','allocations')
       AND current_setting('hospi.dr_generation', true) = s.generation::text
       AND (clock_timestamp() < s.valid_until
            OR (s.inventory_source = 'database' AND NOT s.blocked
                AND s.extended_until IS NOT NULL AND clock_timestamp() < s.extended_until)) THEN
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'Allocation authority is fenced (% generation %)', s.mode,s.generation USING ERRCODE='55000';
END $$;

CREATE OR REPLACE FUNCTION public.dr_expiry_check() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM public.dr_control WHERE singleton AND mode='DATABASE_ONLY'
               AND NOT blocked
               AND (valid_until IS NULL OR valid_until <= clock_timestamp())
               AND NOT (inventory_source='database' AND extended_until IS NOT NULL
                        AND extended_until > clock_timestamp())) THEN
        RAISE EXCEPTION 'Inventory verification expired before commit' USING ERRCODE='55000';
    END IF;
    RETURN NULL;
END $$;

-- B1: secure capability provisioning. Accepts a capability of at least 32
-- characters, stores only its SHA-256 hash, and refuses while manual authority
-- is active so a rotation can never split authority.
CREATE OR REPLACE FUNCTION public.dr_provision_capability(capability text)
RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE s public.dr_control; stamp timestamptz;
BEGIN
    IF capability IS NULL OR length(capability) < 32 THEN
        RAISE EXCEPTION 'Capability must be at least 32 characters' USING ERRCODE='22023';
    END IF;
    SELECT * INTO STRICT s FROM public.dr_control WHERE singleton FOR UPDATE;
    IF s.mode = 'MANUAL_SHEETS' THEN
        RAISE EXCEPTION 'Cannot rotate the capability while manual authority is active' USING ERRCODE='55000';
    END IF;
    stamp := clock_timestamp();
    UPDATE public.dr_monitor SET token_hash = sha256(convert_to(capability,'UTF8')),
           capability_set_at = stamp WHERE singleton;
    RETURN stamp;
END $$;
REVOKE ALL ON FUNCTION public.dr_provision_capability(text) FROM PUBLIC;

-- B6: least-privilege access for a restricted application role. Creates RLS
-- policies for that role only. Anonymous and authenticated roles stay denied.
CREATE OR REPLACE FUNCTION public.dr_grant_app_role(role_name text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE t text;
BEGIN
    IF role_name IS NULL OR role_name !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
        RAISE EXCEPTION 'Invalid role name' USING ERRCODE='22023';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = role_name) THEN
        RAISE EXCEPTION 'Role % does not exist', role_name USING ERRCODE='42704';
    END IF;
    FOREACH t IN ARRAY ARRAY['dr_control','dr_history','dr_baseline','dr_conflicts',
                             'dr_requests','dr_manual_sessions','dr_monitor',
                             'dr_webhook_operations','dr_local_emergency'] LOOP
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO %I', t, role_name);
        IF NOT EXISTS (SELECT FROM pg_policies WHERE schemaname='public' AND tablename=t
                       AND policyname='dr_app_role') THEN
            EXECUTE format('CREATE POLICY dr_app_role ON public.%I FOR ALL TO %I USING (true) WITH CHECK (true)',
                           t, role_name);
        END IF;
    END LOOP;
    EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE public.dr_local_emergency_id_seq TO %I', role_name);
    EXECUTE format('GRANT EXECUTE ON FUNCTION public.dr_census() TO %I', role_name);
END $$;
REVOKE ALL ON FUNCTION public.dr_grant_app_role(text) FROM PUBLIC;

-- Anonymous and authenticated roles must never read the control tables.
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN
        EXECUTE 'REVOKE ALL ON public.dr_control, public.dr_history, public.dr_baseline,
                 public.dr_conflicts, public.dr_requests, public.dr_manual_sessions,
                 public.dr_monitor, public.dr_webhook_operations, public.dr_local_emergency FROM anon';
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') THEN
        EXECUTE 'REVOKE ALL ON public.dr_control, public.dr_history, public.dr_baseline,
                 public.dr_conflicts, public.dr_requests, public.dr_manual_sessions,
                 public.dr_monitor, public.dr_webhook_operations, public.dr_local_emergency FROM authenticated';
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_dr_conflicts_recorded ON public.dr_conflicts (recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_dr_webhook_operations_received ON public.dr_webhook_operations (received_at DESC);
COMMIT;
