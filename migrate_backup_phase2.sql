BEGIN;
ALTER TABLE public.dr_manual_sessions ADD COLUMN IF NOT EXISTS merges jsonb NOT NULL DEFAULT '[]'::jsonb;
CREATE OR REPLACE FUNCTION public.dr_census() RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path=pg_catalog AS $$
DECLARE settings jsonb; orders jsonb := '{"Boys":["Hostel 16A","Hostel 15A","Hostel 4"],"Girls":["Hostel 16C","H10"]}'; g text;
BEGIN
 BEGIN SELECT value::jsonb INTO settings FROM public.app_settings WHERE key='fill_order'; EXCEPTION WHEN others THEN settings:=NULL; END;
 FOREACH g IN ARRAY ARRAY['Boys','Girls'] LOOP
 IF jsonb_typeof(settings->g)='array' THEN
 orders:=jsonb_set(orders,ARRAY[g],coalesce((SELECT jsonb_agg(trim(v)) FROM jsonb_array_elements_text(settings->g) x(v) WHERE trim(v)<>''),'[]'));
 END IF; END LOOP;
 RETURN jsonb_build_object('schema_version',2,'generation',(SELECT generation FROM public.dr_control WHERE singleton),'snapshot_at',transaction_timestamp(),
 'rooms',coalesce((SELECT jsonb_agg(jsonb_build_array("Hostel Name","Room Number","Hostel Type",greatest(0,least("Capacity",coalesce("Bed","Capacity"),5)),"Cleaning" AND "Lock Put") ORDER BY "Hostel Name","Room Number") FROM public.rooms),'[]'),
 'room_details',coalesce((SELECT jsonb_agg(jsonb_build_object('hostel',"Hostel Name",'room',"Room Number",'capacity',"Capacity",'bed',coalesce("Bed","Capacity"),'priority',CASE WHEN coalesce("Bed","Capacity")>="Capacity" THEN 1 ELSE 2 END,'cleaning',"Cleaning",'lock_put',"Lock Put",'password',coalesce("Password",'')) ORDER BY "Hostel Name","Room Number") FROM public.rooms),'[]'),
 'groups',coalesce((SELECT jsonb_agg(jsonb_build_array("Payment ID","Total Males","Total Females","Merged Into") ORDER BY "Payment ID") FROM public.registrations),'[]'),
 'registrations',coalesce((SELECT jsonb_agg(jsonb_build_object('Payment ID',"Payment ID",'Name',coalesce("Name",''),'Team Name',coalesce("Team Name",''),'Total Males',"Total Males",'Total Females',"Total Females",'Merged Into',"Merged Into") ORDER BY "Payment ID") FROM public.registrations),'[]'),
 'fill_order',orders,'ready',coalesce((SELECT lower(value) IN ('1','true','yes') FROM public.app_settings WHERE key='only_ready_rooms'),true));
END $$;
CREATE OR REPLACE FUNCTION public.dr_prepare_manual(capability text,supported_schema integer) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
 IF supported_schema IS DISTINCT FROM 2 THEN RETURN jsonb_build_object('ok',false,'reason','Unsupported census schema'); END IF;
 IF NOT EXISTS (SELECT FROM public.dr_monitor WHERE singleton AND token_hash=sha256(convert_to(capability,'UTF8'))) THEN RAISE insufficient_privilege; END IF;
 IF NOT EXISTS (SELECT FROM public.rooms) OR NOT EXISTS (SELECT FROM public.registrations) THEN RETURN jsonb_build_object('ok',false,'reason','Incomplete inventory'); END IF;
 IF (public.dr_census()->>'schema_version')::integer<>supported_schema THEN RETURN jsonb_build_object('ok',false,'reason','Census schema unavailable'); END IF;
 RETURN public.dr_prepare_manual(capability);
END $$;
REVOKE ALL ON FUNCTION public.dr_prepare_manual(text,integer) FROM PUBLIC;
DO $$ BEGIN
 IF EXISTS(SELECT FROM pg_roles WHERE rolname='anon') THEN GRANT EXECUTE ON FUNCTION public.dr_prepare_manual(text,integer) TO anon; END IF;
END $$;
CREATE OR REPLACE FUNCTION public.dr_guard_write() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s public.dr_control;
BEGIN
    SELECT * INTO STRICT s FROM public.dr_control WHERE singleton FOR SHARE;
    IF TG_TABLE_NAME='registrations' AND TG_OP='UPDATE' AND s.mode='MANUAL_SHEETS' AND current_setting('hospi.dr_merge_import',true)=s.generation::text THEN RETURN NULL; END IF;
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

CREATE OR REPLACE FUNCTION public.dr_guard_merge_columns() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF current_setting('hospi.dr_merge_import',true) IS NOT NULL AND current_setting('hospi.dr_merge_import',true)<>'' AND (to_jsonb(NEW)-'Merged Into') IS DISTINCT FROM (to_jsonb(OLD)-'Merged Into') THEN RAISE EXCEPTION 'Recovery merge may only update Merged Into'; END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS dr_merge_columns ON public.registrations;
CREATE TRIGGER dr_merge_columns BEFORE UPDATE ON public.registrations FOR EACH ROW WHEN (current_setting('hospi.dr_merge_import',true) IS NOT NULL AND current_setting('hospi.dr_merge_import',true)<>'') EXECUTE FUNCTION public.dr_guard_merge_columns();
COMMIT;
