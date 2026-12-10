BEGIN;
ALTER TABLE public.dr_manual_sessions ADD COLUMN IF NOT EXISTS imported_at timestamptz;
CREATE OR REPLACE FUNCTION public.dr_guard_write() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s public.dr_control;
BEGIN
    SELECT * INTO STRICT s FROM public.dr_control WHERE singleton FOR SHARE;
    IF s.mode = 'NORMAL' THEN RETURN NULL; END IF;
    IF s.mode IN ('MANUAL_SHEETS','RECOVERING','DATABASE_ONLY') AND TG_TABLE_NAME = 'allocations'
       AND current_setting('hospi.dr_import',true) = s.generation::text THEN RETURN NULL; END IF;
    IF s.mode = 'DATABASE_ONLY' AND TG_TABLE_NAME IN ('registrations','allocations')
       AND current_setting('hospi.dr_generation', true) = s.generation::text
       AND NOT s.blocked AND clock_timestamp() <
            (CASE WHEN s.inventory_source = 'database' THEN s.extended_until ELSE s.valid_until END) THEN
        RETURN NULL;
    END IF;
    RAISE EXCEPTION 'Allocation authority is fenced (% generation %)', s.mode,s.generation USING ERRCODE='55000';
END $$;

CREATE OR REPLACE FUNCTION public.dr_expiry_check() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM public.dr_control WHERE singleton AND mode='DATABASE_ONLY'
               AND (blocked OR NOT coalesce(clock_timestamp() <
                   CASE WHEN inventory_source='database' THEN extended_until ELSE valid_until END,false))) THEN
        RAISE EXCEPTION 'Inventory verification expired before commit' USING ERRCODE='55000';
    END IF;
    RETURN NULL;
END $$;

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
        RETURN jsonb_build_object('ok',true,'mode',s.mode,'generation',s.generation,'snapshot_at',(SELECT opened_at FROM public.dr_manual_sessions WHERE generation=s.generation),'base',occupancy, 'census',(SELECT census FROM public.dr_manual_sessions WHERE generation=s.generation));
    END IF;
    IF heartbeat > clock_timestamp()-interval '3 minutes' OR s.mode <> 'NORMAL' OR s.verified_at IS NULL
       OR s.verified_at < clock_timestamp()-interval '5 minutes' OR s.valid_until IS NULL
       OR s.valid_until <= clock_timestamp() THEN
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
    RETURN jsonb_build_object('ok',true,'mode','MANUAL_SHEETS','generation',gen,'snapshot_at',(SELECT opened_at FROM public.dr_manual_sessions WHERE generation=gen),'base',occupancy,'census',(SELECT census FROM public.dr_manual_sessions WHERE generation=gen));
END $$;
CREATE OR REPLACE FUNCTION public.dr_grant_app_role(role_name text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE t text;
BEGIN
    IF role_name IS NULL OR role_name IN ('anon','authenticated','public') OR role_name !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
        RAISE EXCEPTION 'Invalid role name' USING ERRCODE='22023';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = role_name) THEN
        RAISE EXCEPTION 'Role % does not exist', role_name USING ERRCODE='42704';
    END IF;
    FOREACH t IN ARRAY ARRAY['dr_control','dr_history','dr_baseline','dr_conflicts',
                             'dr_requests','dr_manual_sessions','dr_monitor',
                             'dr_webhook_operations','dr_local_emergency'] LOOP
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO %I', t, role_name);
        EXECUTE format('DROP POLICY IF EXISTS dr_app_role ON public.%I', t);
        EXECUTE format('CREATE POLICY dr_app_role ON public.%I FOR ALL TO %I USING (true) WITH CHECK (true)', t, role_name);
    END LOOP;
    EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE public.dr_local_emergency_id_seq TO %I', role_name);
    EXECUTE format('GRANT EXECUTE ON FUNCTION public.dr_census() TO %I', role_name);
END $$;
COMMIT;
