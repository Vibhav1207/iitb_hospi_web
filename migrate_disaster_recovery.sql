BEGIN;
CREATE TABLE IF NOT EXISTS public.dr_control (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    mode text NOT NULL DEFAULT 'NORMAL' CHECK (mode IN ('NORMAL','DATABASE_ONLY','MANUAL_SHEETS','RECOVERING')),
    generation bigint NOT NULL DEFAULT 1,
    failures integer NOT NULL DEFAULT 0,
    successes integer NOT NULL DEFAULT 0,
    blocked boolean NOT NULL DEFAULT false,
    next_probe timestamptz,
    verified_at timestamptz,
    valid_until timestamptz,
    last_sync timestamptz,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    reason text NOT NULL DEFAULT 'Initialized',
    checkpoint text NOT NULL DEFAULT 'idle'
);
INSERT INTO public.dr_control DEFAULT VALUES ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS public.dr_history (
    generation bigint PRIMARY KEY, mode text NOT NULL, reason text NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS public.dr_baseline (kind text PRIMARY KEY, snapshot jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS public.dr_conflicts (
    generation bigint NOT NULL, kind text NOT NULL, baseline jsonb, observed jsonb, desired jsonb,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY (generation,kind)
);
-- A share lock lasts through commit and serializes the write with authority transfer.
CREATE OR REPLACE FUNCTION public.dr_guard_write() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s public.dr_control;
BEGIN
    SELECT * INTO STRICT s FROM public.dr_control WHERE singleton FOR SHARE;
    IF s.mode = 'NORMAL' THEN RETURN NULL; END IF;
    IF s.mode IN ('MANUAL_SHEETS','RECOVERING') AND TG_TABLE_NAME = 'allocations'
       AND current_setting('hospi.dr_import',true) = s.generation::text THEN RETURN NULL; END IF;
    IF s.mode = 'DATABASE_ONLY' AND TG_TABLE_NAME IN ('registrations','allocations')
       AND current_setting('hospi.dr_generation', true) = s.generation::text
       AND clock_timestamp() < s.valid_until THEN RETURN NULL; END IF;
    RAISE EXCEPTION 'Allocation authority is fenced (% generation %)', s.mode,s.generation USING ERRCODE='55000';
END $$;
DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['rooms','allocations','registrations'] LOOP
        IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgname='dr_guard' AND tgrelid=('public.'||rel)::regclass) THEN
            EXECUTE format('CREATE TRIGGER dr_guard BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.%I FOR EACH STATEMENT EXECUTE FUNCTION public.dr_guard_write()', rel);
        END IF;
    END LOOP;
END $$;

CREATE TABLE IF NOT EXISTS public.dr_manual_sessions (
    generation bigint PRIMARY KEY, opened_at timestamptz NOT NULL DEFAULT now(),
    base jsonb NOT NULL, sealed jsonb, journal jsonb
);
CREATE TABLE IF NOT EXISTS public.dr_requests (
    request_id text NOT NULL, endpoint text NOT NULL, fingerprint text NOT NULL, payment_id text NOT NULL,
    committed_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (endpoint, request_id)
);
CREATE OR REPLACE FUNCTION public.dr_expiry_check() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM public.dr_control WHERE singleton AND mode='DATABASE_ONLY'
               AND (valid_until IS NULL OR valid_until <= clock_timestamp())) THEN
        RAISE EXCEPTION 'Inventory verification expired before commit' USING ERRCODE='55000';
    END IF;
    RETURN NULL;
END $$;
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgname='dr_expiry' AND tgrelid='public.allocations'::regclass) THEN
        CREATE CONSTRAINT TRIGGER dr_expiry AFTER INSERT OR UPDATE OR DELETE ON public.allocations
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.dr_expiry_check();
    END IF;
END $$;
CREATE OR REPLACE FUNCTION public.dr_invalidate_rooms() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE public.dr_control SET valid_until=NULL WHERE singleton AND valid_until IS NOT NULL;
    RETURN NULL;
END $$;
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgname='dr_inventory_change' AND tgrelid='public.rooms'::regclass) THEN
        CREATE TRIGGER dr_inventory_change AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.rooms
            FOR EACH STATEMENT EXECUTE FUNCTION public.dr_invalidate_rooms();
    END IF;
END $$;
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['dr_control','dr_history','dr_baseline','dr_conflicts','dr_requests','dr_manual_sessions'] LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY',t);
    END LOOP;
END $$;

-- The optional bound monitor has one capability: fence an unresponsive backend
-- and read its committed occupancy. It cannot grant database write authority.
CREATE TABLE IF NOT EXISTS public.dr_monitor (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    token_hash bytea, last_backend timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE public.dr_monitor ENABLE ROW LEVEL SECURITY;
INSERT INTO public.dr_monitor DEFAULT VALUES ON CONFLICT DO NOTHING;
CREATE OR REPLACE FUNCTION public.dr_census() RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
  SELECT jsonb_build_object(
    'rooms', COALESCE((SELECT jsonb_agg(jsonb_build_array("Hostel Name","Room Number","Hostel Type",
        least("Capacity","Bed",5),"Cleaning" AND "Lock Put") ORDER BY "Hostel Name","Room Number")
        FROM public.rooms),'[]'::jsonb),
    'groups',COALESCE((SELECT jsonb_agg(jsonb_build_array("Payment ID","Total Males","Total Females","Merged Into")
        ORDER BY "Payment ID") FROM public.registrations),'[]'::jsonb),
    'ready',coalesce((SELECT lower(value) IN ('1','true','yes') FROM public.app_settings WHERE key='only_ready_rooms'),true)
  );
$$;
REVOKE ALL ON FUNCTION public.dr_census() FROM PUBLIC;
ALTER TABLE public.dr_manual_sessions ADD COLUMN IF NOT EXISTS census jsonb;
CREATE OR REPLACE FUNCTION public.dr_prepare_manual(capability text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    s public.dr_control; heartbeat timestamptz; occupancy jsonb; gen bigint;
BEGIN
    SELECT last_backend INTO heartbeat FROM public.dr_monitor
        WHERE singleton AND token_hash=sha256(convert_to(capability,'UTF8'));
    IF heartbeat IS NULL THEN RAISE insufficient_privilege; END IF;
    IF NOT pg_try_advisory_xact_lock(hashtext('hospi_dr_io'))
       OR NOT pg_try_advisory_xact_lock(hashtext('hospi_allot')) THEN
        RETURN jsonb_build_object('ok',false,'reason','Writers draining');
    END IF;
    SELECT * INTO STRICT s FROM public.dr_control WHERE singleton FOR UPDATE;
    IF s.mode='MANUAL_SHEETS' THEN
        SELECT base INTO STRICT occupancy FROM public.dr_manual_sessions WHERE generation=s.generation;
        RETURN jsonb_build_object('ok',true,'mode',s.mode,'generation',s.generation,'base',occupancy, 'census',(SELECT census FROM public.dr_manual_sessions WHERE generation=s.generation));
    END IF;
    IF heartbeat > clock_timestamp()-interval '3 minutes' OR s.mode <> 'NORMAL' THEN
        RETURN jsonb_build_object('ok',false,'reason','Database authority retained');
    END IF;
    SELECT COALESCE(jsonb_agg(jsonb_build_array(a."Hostel Name",a."Room Number") ||
           to_jsonb(array_remove(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"],NULL))
           ORDER BY a."Hostel Name",a."Room Number"),'[]'::jsonb) INTO occupancy
           FROM public.allocations a WHERE coalesce(a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5") IS NOT NULL;
    UPDATE public.dr_control SET mode='MANUAL_SHEETS',generation=generation+1,checkpoint='manual',
           changed_at=clock_timestamp(),reason='Independent monitor fenced backend; verify physical inventory'
           WHERE singleton RETURNING generation INTO gen;
    INSERT INTO public.dr_history(generation,mode,reason) VALUES(gen,'MANUAL_SHEETS','Independent monitor handoff');
    INSERT INTO public.dr_manual_sessions(generation,base,census) VALUES(gen,occupancy,public.dr_census());
    RETURN jsonb_build_object('ok',true,'mode','MANUAL_SHEETS','generation',gen,'base',occupancy,'census',(SELECT census FROM public.dr_manual_sessions WHERE generation=gen));
END $$;
REVOKE ALL ON FUNCTION public.dr_prepare_manual(text) FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN
        GRANT EXECUTE ON FUNCTION public.dr_prepare_manual(text) TO anon;
    END IF;
END $$;
COMMIT;
