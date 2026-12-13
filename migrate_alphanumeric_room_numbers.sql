-- AWS ONLY. REVIEW/RESTORE-REHEARSAL REQUIRED. Do not execute against production yet.
-- Stop web, bulk, notification and sync workers and Apps Script/manual edits first.
-- Save audit-room-identifiers.sql output and a full database backup before execution.
BEGIN;
SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '120s';
SELECT pg_advisory_xact_lock(hashtext('hospi_allot'));
SELECT pg_advisory_xact_lock(hashtext('hospi_dr_io'));
LOCK TABLE public.rooms, public.allocations IN ACCESS EXCLUSIVE MODE;
SET CONSTRAINTS ALL IMMEDIATE;

CREATE TEMP TABLE room_id_columns (
 relid oid NOT NULL, attnum smallint NOT NULL, name text NOT NULL,
 original_type text NOT NULL, PRIMARY KEY(relid,attnum)
) ON COMMIT DROP;
INSERT INTO room_id_columns
 SELECT c.oid,a.attnum,a.attname,format_type(a.atttypid,a.atttypmod)
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 JOIN pg_attribute a ON a.attrelid=c.oid
 WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
 AND a.attname IN ('Room Number','room_number','room_no');

-- Include room-key children even when their FK column has a different name/schema.
DO $$ DECLARE added integer; BEGIN
 LOOP
   INSERT INTO room_id_columns
   SELECT DISTINCT a.attrelid,a.attnum,a.attname,format_type(a.atttypid,a.atttypmod)
   FROM pg_constraint f CROSS JOIN LATERAL generate_subscripts(f.confkey,1) AS fk_part(n)
   JOIN room_id_columns r ON r.relid=f.confrelid AND r.attnum=f.confkey[fk_part.n]
   JOIN pg_attribute a ON a.attrelid=f.conrelid AND a.attnum=f.conkey[fk_part.n]
   WHERE f.contype='f' ON CONFLICT DO NOTHING;
   GET DIAGNOSTICS added = ROW_COUNT;
   EXIT WHEN added=0;
 END LOOP;
END $$;

DO $$ DECLARE rec_rel record; dependencies text; BEGIN
 IF (SELECT count(*) FROM room_id_columns WHERE relid IN ('public.rooms'::regclass,'public.allocations'::regclass)
     AND name='Room Number')<>2 THEN
   RAISE EXCEPTION 'Expected rooms and allocations Room Number columns';
 END IF;
 IF to_regclass('public.dr_control') IS NOT NULL THEN
   IF EXISTS (SELECT FROM public.dr_control WHERE mode<>'NORMAL') THEN
     RAISE EXCEPTION 'Resolve DR/manual sessions and return authority to NORMAL before migration';
   END IF;
 END IF;
 FOR rec_rel IN SELECT DISTINCT relid FROM room_id_columns ORDER BY relid LOOP
   EXECUTE format('LOCK TABLE %s IN ACCESS EXCLUSIVE MODE',rec_rel.relid::regclass);
 END LOOP;
 IF EXISTS (SELECT FROM room_id_columns ric JOIN pg_class c ON c.oid=ric.relid
            WHERE c.relkind<>'r' OR c.relispartition) THEN
   RAISE EXCEPTION 'Partitioned room tables require a separately reviewed migration';
 END IF;
 IF EXISTS (SELECT FROM room_id_columns WHERE original_type NOT IN
            ('smallint','integer','bigint','text','character varying')
            AND original_type !~ '^character varying\([0-9]+\)$') THEN
   RAISE EXCEPTION 'Unexpected room column type; inspect saved catalog audit';
 END IF;
 IF EXISTS (SELECT FROM room_id_columns ric JOIN pg_attribute a
            ON a.attrelid=ric.relid AND a.attnum=ric.attnum
            WHERE a.attidentity<>'' OR a.attgenerated<>'' OR a.atthasdef) THEN
   RAISE EXCEPTION 'Room defaults/identity/generated expressions require explicit review';
 END IF;
 SELECT string_agg(DISTINCT v.oid::regclass::text,', ') INTO dependencies
 FROM room_id_columns ric JOIN pg_depend d
 ON d.refclassid='pg_class'::regclass AND d.refobjid=ric.relid AND d.refobjsubid=ric.attnum
 JOIN pg_rewrite w ON d.classid='pg_rewrite'::regclass AND w.oid=d.objid
 JOIN pg_class v ON v.oid=w.ev_class AND v.relkind IN ('v','m');
 IF dependencies IS NOT NULL THEN
   RAISE EXCEPTION 'Dependent views/materialized views need a reviewed preservation plan: %',dependencies;
 END IF;
 IF EXISTS (SELECT FROM room_id_columns ric JOIN pg_depend d
            ON d.refclassid='pg_class'::regclass AND d.refobjid=ric.relid AND d.refobjsubid=ric.attnum
            WHERE d.classid='pg_proc'::regclass) THEN
   RAISE EXCEPTION 'Column-bound routines require a separately reviewed type/return contract';
 END IF;
 IF EXISTS (SELECT FROM room_id_columns ric JOIN pg_depend d
            ON d.refclassid='pg_class'::regclass AND d.refobjid=ric.relid AND d.refobjsubid=ric.attnum
            JOIN pg_constraint c ON d.classid='pg_constraint'::regclass AND c.oid=d.objid
            WHERE c.contype IN ('c','x')) THEN
   RAISE EXCEPTION 'Room check/exclusion constraints need review for numeric assumptions';
 END IF;
 IF EXISTS (SELECT FROM room_id_columns ric JOIN pg_depend d
            ON d.refclassid='pg_class'::regclass AND d.refobjid=ric.relid AND d.refobjsubid=ric.attnum
            JOIN pg_index i ON d.classid='pg_class'::regclass AND i.indexrelid=d.objid
            WHERE i.indexprs IS NOT NULL OR i.indpred IS NOT NULL) THEN
   RAISE EXCEPTION 'Room expression/partial indexes need explicit review';
 END IF;
END $$;

CREATE TEMP TABLE room_foreign_keys ON COMMIT DROP AS
 SELECT DISTINCT f.conrelid,f.conname,pg_get_constraintdef(f.oid) AS definition,
        obj_description(f.oid,'pg_constraint') AS comment
 FROM pg_constraint f WHERE f.contype='f' AND EXISTS (
   SELECT FROM room_id_columns r WHERE
   (r.relid=f.conrelid AND r.attnum=ANY(f.conkey)) OR
   (r.relid=f.confrelid AND r.attnum=ANY(f.confkey))
 );
CREATE TEMP TABLE room_key_constraints ON COMMIT DROP AS
 SELECT c.conrelid,c.conname,c.contype,c.conkey,c.condeferrable,c.condeferred
 FROM pg_constraint c WHERE c.contype IN ('p','u')
 AND c.conrelid IN (SELECT relid FROM room_id_columns);
CREATE TEMP TABLE room_index_names ON COMMIT DROP AS
 SELECT i.indrelid,c.relname,i.indisunique,i.indisprimary
 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
 WHERE i.indrelid IN (SELECT relid FROM room_id_columns);

-- Compare every field of every row after canonicalizing only room-column types.
-- Allocation member columns/positions, occupied beds and room attributes are covered.
CREATE FUNCTION pg_temp.room_rows(target_relid oid) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE rec_col record; expression text := 'to_jsonb(t)'; answer jsonb;
BEGIN
 FOR rec_col IN SELECT name FROM room_id_columns WHERE relid=target_relid ORDER BY attnum LOOP
   expression := format('(%s || jsonb_build_object(%L,t.%I::text))',expression,rec_col.name,rec_col.name);
 END LOOP;
 EXECUTE format('SELECT coalesce(jsonb_agg(data ORDER BY data::text),''[]''::jsonb) '
                'FROM (SELECT %s AS data FROM %s t) s',expression,target_relid::regclass) INTO answer;
 RETURN answer;
END $$;
CREATE TEMP TABLE room_rows_before ON COMMIT DROP AS
 SELECT relid,pg_temp.room_rows(relid) AS rows FROM (SELECT DISTINCT relid FROM room_id_columns) distinct_rels;

DO $$ DECLARE rec_fk record; rec_col record; BEGIN
 FOR rec_fk IN SELECT * FROM room_foreign_keys LOOP
   EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I',rec_fk.conrelid::regclass,rec_fk.conname);
 END LOOP;
 FOR rec_col IN SELECT * FROM room_id_columns ORDER BY relid,attnum LOOP
   IF rec_col.original_type<>'text' THEN
     EXECUTE format('ALTER TABLE %s ALTER COLUMN %I TYPE text USING %I::text',
                    rec_col.relid::regclass,rec_col.name,rec_col.name);
   END IF;
 END LOOP;
END $$;
SET CONSTRAINTS ALL IMMEDIATE;
DO $$ DECLARE rec_fk record; rec_before record; BEGIN
 FOR rec_fk IN SELECT * FROM room_foreign_keys LOOP
   EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s',rec_fk.conrelid::regclass,rec_fk.conname,rec_fk.definition);
   IF rec_fk.comment IS NOT NULL THEN
     EXECUTE format('COMMENT ON CONSTRAINT %I ON %s IS %L',rec_fk.conname,rec_fk.conrelid::regclass,rec_fk.comment);
   END IF;
 END LOOP;
 FOR rec_before IN SELECT * FROM room_rows_before LOOP
   IF rec_before.rows IS DISTINCT FROM pg_temp.room_rows(rec_before.relid) THEN
     RAISE EXCEPTION 'Rows, room keys, member slots or bed occupancy changed in %',rec_before.relid::regclass;
   END IF;
 END LOOP;
 IF EXISTS (SELECT FROM room_foreign_keys old WHERE NOT EXISTS (
   SELECT FROM pg_constraint c WHERE c.conrelid=old.conrelid AND c.conname=old.conname
   AND c.contype='f' AND pg_get_constraintdef(c.oid)=old.definition
 )) THEN RAISE EXCEPTION 'Foreign key definitions changed'; END IF;
 IF EXISTS (SELECT FROM room_key_constraints old WHERE NOT EXISTS (
   SELECT FROM pg_constraint c WHERE c.conrelid=old.conrelid AND c.conname=old.conname
   AND c.contype=old.contype AND c.conkey=old.conkey
   AND c.condeferrable=old.condeferrable AND c.condeferred=old.condeferred
 )) THEN RAISE EXCEPTION 'Primary/unique key metadata changed'; END IF;
 IF EXISTS (SELECT FROM room_index_names old WHERE NOT EXISTS (
   SELECT FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
   WHERE i.indrelid=old.indrelid AND c.relname=old.relname
   AND i.indisunique=old.indisunique AND i.indisprimary=old.indisprimary AND i.indisvalid
 )) THEN RAISE EXCEPTION 'An index was lost or invalidated'; END IF;
END $$;

-- Force fresh room validation/ETags; do not rewrite any historical JSON or enqueue notifications.
DO $$ BEGIN
 IF to_regclass('public.dr_control') IS NOT NULL THEN
   UPDATE public.dr_control SET valid_until=NULL,verified_at=NULL WHERE singleton;
 END IF;
 IF to_regclass('public.sync_state') IS NOT NULL THEN
   UPDATE public.sync_state SET version=version+1,updated_at=now()
   WHERE key IN ('rooms_config','allotments');
 END IF;
END $$;
SET CONSTRAINTS ALL IMMEDIATE;
COMMIT;
-- Existing integer 1 becomes text '1'. Historical zeros already lost by INTEGER
-- cannot be reconstructed. Newly imported '001', 'A001', 'A2', 'A10' stay distinct.
-- Run ANALYZE on affected tables separately after approval; no Sheets push/reset is required.
