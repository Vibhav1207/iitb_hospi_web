-- OPTIONAL EARLY ROLLBACK ONLY. Prepared, not executed. Requires approval/backups.
-- Use ONLY if the saved audit confirms exactly the two original INTEGER columns.
-- Once A001/001/noncanonical labels or new dependencies exist, restore paired
-- database/Sheets backups instead; never strip prefixes/zeros or delete new rows.
BEGIN;
SET LOCAL lock_timeout='10s';
SET LOCAL statement_timeout='120s';
SELECT pg_advisory_xact_lock(hashtext('hospi_allot'));
SELECT pg_advisory_xact_lock(hashtext('hospi_dr_io'));
LOCK TABLE public.rooms,public.allocations IN ACCESS EXCLUSIVE MODE;
SET CONSTRAINTS ALL IMMEDIATE;
DO $$ DECLARE rel regclass; bad boolean; BEGIN
 IF (SELECT count(*) FROM information_schema.columns WHERE table_schema='public'
     AND column_name IN ('Room Number','room_number','room_no'))<>2 THEN
   RAISE EXCEPTION 'Rollback requires exactly the two audited original room columns';
 END IF;
 IF to_regclass('public.dr_control') IS NOT NULL THEN
   IF EXISTS (SELECT FROM public.dr_control WHERE mode<>'NORMAL') THEN
     RAISE EXCEPTION 'Return DR authority to NORMAL before rollback';
   END IF;
 END IF;
 IF EXISTS (SELECT FROM information_schema.columns WHERE table_schema='public'
            AND column_name IN ('Room Number','room_number','room_no')
            AND table_name NOT IN ('rooms','allocations')) THEN
   RAISE EXCEPTION 'Additional room columns: use saved audit to prepare exact rollback';
 END IF;
 FOREACH rel IN ARRAY ARRAY['public.rooms'::regclass,'public.allocations'::regclass] LOOP
   EXECUTE format('SELECT EXISTS (SELECT FROM %s WHERE "Room Number" IS NULL OR '
     '"Room Number" !~ ''^(0|[1-9][0-9]*|-[1-9][0-9]*)$'')',rel) INTO bad;
   IF bad THEN RAISE EXCEPTION 'Noncanonical/alphanumeric room IDs in %: rollback refused',rel; END IF;
   EXECUTE format('SELECT EXISTS (SELECT FROM %s WHERE "Room Number"::numeric '
     'NOT BETWEEN -2147483648 AND 2147483647)',rel) INTO bad;
   IF bad THEN RAISE EXCEPTION 'Out-of-range room ID in %',rel; END IF;
 END LOOP;
 IF EXISTS (SELECT FROM pg_constraint WHERE contype='f'
            AND confrelid IN ('public.rooms'::regclass,'public.allocations'::regclass)
            AND conrelid NOT IN ('public.rooms'::regclass,'public.allocations'::regclass)) THEN
   RAISE EXCEPTION 'Additional FK children: restore via separately reviewed rollback';
 END IF;
END $$;
CREATE TEMP TABLE rollback_room_fks ON COMMIT DROP AS
 SELECT conrelid,conname,pg_get_constraintdef(oid) AS definition FROM pg_constraint
 WHERE contype='f' AND confrelid IN ('public.rooms'::regclass,'public.allocations'::regclass);
CREATE TEMP TABLE rollback_room_rows ON COMMIT DROP AS
 SELECT 'public.rooms'::regclass AS relation,
        coalesce(jsonb_agg(to_jsonb(r) ORDER BY to_jsonb(r)::text),'[]'::jsonb) AS data FROM public.rooms r
 UNION ALL
 SELECT 'public.allocations'::regclass,
        coalesce(jsonb_agg(to_jsonb(a) ORDER BY to_jsonb(a)::text),'[]'::jsonb) FROM public.allocations a;
DO $$ DECLARE rec_fk record; rec_row record; current_rows jsonb; BEGIN
 FOR rec_fk IN SELECT * FROM rollback_room_fks LOOP
   EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',rec_fk.conrelid::regclass,rec_fk.conname);
 END LOOP;
 ALTER TABLE public.allocations ALTER COLUMN "Room Number" TYPE integer USING "Room Number"::integer;
 ALTER TABLE public.rooms ALTER COLUMN "Room Number" TYPE integer USING "Room Number"::integer;
 FOR rec_fk IN SELECT * FROM rollback_room_fks LOOP
   EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s',rec_fk.conrelid::regclass,rec_fk.conname,rec_fk.definition);
 END LOOP;
 FOR rec_row IN SELECT * FROM rollback_room_rows LOOP
   EXECUTE format('SELECT coalesce(jsonb_agg(data ORDER BY data::text),''[]''::jsonb) FROM '
     '(SELECT to_jsonb(t)||jsonb_build_object(''Room Number'',t."Room Number"::text) AS data FROM %s t) s',
     rec_row.relation) INTO current_rows;
   IF current_rows IS DISTINCT FROM rec_row.data THEN RAISE EXCEPTION 'Rollback row/slot verification failed'; END IF;
 END LOOP;
END $$;
DO $$ BEGIN
 IF to_regclass('public.dr_control') IS NOT NULL THEN
   UPDATE public.dr_control SET valid_until=NULL,verified_at=NULL WHERE singleton;
 END IF;
 IF to_regclass('public.sync_state') IS NOT NULL THEN
   UPDATE public.sync_state SET version=version+1,updated_at=now() WHERE key IN ('rooms_config','allotments');
 END IF;
END $$;
SET CONSTRAINTS ALL IMMEDIATE;
COMMIT;
