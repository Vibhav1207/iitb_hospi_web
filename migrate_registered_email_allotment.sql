-- REVIEW ONLY: one-time Supabase migration. Stop ALL application/Sheets writers first.
-- Requires existing runtime/outbox migrations. Does not modify registration keys,
-- merges, logs, recovery JSON, or accommodation notification records.
BEGIN;
SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '120s';
SELECT pg_advisory_xact_lock(hashtext('hospi_allot'));
SELECT pg_advisory_xact_lock(hashtext('hospi_dr_io'));
LOCK TABLE public.registrations, public.allocations, public.rooms,
           public.sheet_sync_outbox, public.sync_state IN ACCESS EXCLUSIVE MODE;
SET CONSTRAINTS ALL IMMEDIATE;

DO $$ BEGIN
 IF EXISTS (SELECT FROM pg_constraint WHERE conrelid='public.allocations'::regclass
            AND conname='allocations_registered_emails') THEN
   RAISE EXCEPTION 'Email allocation migration already applied';
 END IF;
 IF to_regclass('public.dr_control') IS NOT NULL THEN
   IF EXISTS (SELECT FROM public.dr_control WHERE mode <> 'NORMAL') THEN
     RAISE EXCEPTION 'Return disaster recovery to NORMAL before migration';
   END IF;
 END IF;
 IF EXISTS (SELECT lower(btrim("Email")) FROM public.registrations
            WHERE nullif(btrim("Email"),'') IS NOT NULL
            GROUP BY lower(btrim("Email")) HAVING count(*) > 1) THEN
   RAISE EXCEPTION 'Duplicate normalized registered emails';
 END IF;
END $$;

-- Transaction-local evidence only; no permanent identifier history table.
CREATE TEMP TABLE email_registrations_before ON COMMIT DROP AS TABLE public.registrations;
CREATE TEMP TABLE email_rooms_before ON COMMIT DROP AS TABLE public.rooms;
CREATE TEMP TABLE email_allocations_before ON COMMIT DROP AS TABLE public.allocations;
CREATE TEMP TABLE email_slots_before ON COMMIT DROP AS
 SELECT a."Hostel Name" AS hostel,a."Room Number" AS room,m.slot,m.original_id,
        r."Payment ID" AS registration_id,lower(nullif(btrim(r."Email"),'')) AS email
 FROM email_allocations_before a CROSS JOIN LATERAL
 unnest(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"])
 WITH ORDINALITY m(original_id,slot)
 LEFT JOIN email_registrations_before r ON r."Payment ID"=m.original_id;
CREATE TEMP TABLE email_bed_counts_before ON COMMIT DROP AS
 SELECT hostel,room,count(*) FILTER (WHERE nullif(original_id,'') IS NOT NULL) AS occupied
 FROM email_slots_before GROUP BY hostel,room;

DO $$ BEGIN
 IF EXISTS (SELECT FROM email_slots_before WHERE nullif(original_id,'') IS NOT NULL
            AND (registration_id IS NULL OR email IS NULL OR length(email)>150
                 OR email !~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$')) THEN
   RAISE EXCEPTION 'Allocated member has no registration or valid registered email';
 END IF;
END $$;

-- Save only the five member FKs; retain their names, actions and deferrability.
CREATE TEMP TABLE email_member_fks ON COMMIT DROP AS
 SELECT c.conname,pg_get_constraintdef(c.oid) AS definition
 FROM pg_constraint c JOIN pg_attribute a
 ON a.attrelid=c.conrelid AND a.attnum=c.conkey[1]
 JOIN pg_attribute target ON target.attrelid=c.confrelid AND target.attnum=c.confkey[1]
 WHERE c.contype='f' AND c.conrelid='public.allocations'::regclass
 AND c.confrelid='public.registrations'::regclass
 AND cardinality(c.conkey)=1 AND cardinality(c.confkey)=1
 AND a.attname IN ('Mem 1','Mem 2','Mem 3','Mem 4','Mem 5')
 AND target.attname='Payment ID';
DO $$ DECLARE r record; BEGIN
 IF (SELECT count(*) FROM email_member_fks) <> 5 THEN
   RAISE EXCEPTION 'Expected five Payment ID member FKs; review installed schema';
 END IF;
 FOR r IN SELECT * FROM email_member_fks LOOP
   EXECUTE format('ALTER TABLE public.allocations DROP CONSTRAINT %I',r.conname);
 END LOOP;
 FOR r IN SELECT generate_series(1,5) AS n LOOP
   EXECUTE format('ALTER TABLE public.allocations ALTER COLUMN %I TYPE text','Mem '||r.n);
 END LOOP;
END $$;

-- Missing emails are allowed for unallocated registrations. No keys are changed.
UPDATE public.registrations SET "Email"=lower(nullif(btrim("Email"),''))
 WHERE "Email" IS DISTINCT FROM lower(nullif(btrim("Email"),''));
SET CONSTRAINTS ALL IMMEDIATE; -- Drain deferred trigger events before DDL.
ALTER TABLE public.registrations
 ADD CONSTRAINT registrations_email_allocation_unique UNIQUE ("Email"),
 ADD CONSTRAINT registrations_email_normalized
 CHECK ("Email" IS NULL OR ("Email"=lower(btrim("Email")) AND "Email"<>''));

UPDATE public.allocations a SET
 "Mem 1"=e.m1,"Mem 2"=e.m2,"Mem 3"=e.m3,"Mem 4"=e.m4,"Mem 5"=e.m5
 FROM (
   SELECT hostel,room,max(email) FILTER (WHERE slot=1) AS m1,
     max(email) FILTER (WHERE slot=2) AS m2,max(email) FILTER (WHERE slot=3) AS m3,
     max(email) FILTER (WHERE slot=4) AS m4,max(email) FILTER (WHERE slot=5) AS m5
   FROM email_slots_before GROUP BY hostel,room
 ) e WHERE a."Hostel Name"=e.hostel AND a."Room Number"=e.room;
SET CONSTRAINTS ALL IMMEDIATE; -- In particular, flush the deferred dr_expiry trigger.

DO $$ DECLARE r record; BEGIN
 FOR r IN SELECT * FROM email_member_fks LOOP
   EXECUTE format('ALTER TABLE public.allocations ADD CONSTRAINT %I %s',
     r.conname,replace(r.definition,'("Payment ID")','("Email")'));
 END LOOP;
END $$;
ALTER TABLE public.allocations ADD CONSTRAINT allocations_registered_emails CHECK (
 ("Mem 1" IS NULL OR "Mem 1" ~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$') AND
 ("Mem 2" IS NULL OR "Mem 2" ~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$') AND
 ("Mem 3" IS NULL OR "Mem 3" ~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$') AND
 ("Mem 4" IS NULL OR "Mem 4" ~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$') AND
 ("Mem 5" IS NULL OR "Mem 5" ~ '^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$'));

-- Verify row identities, all non-member fields, bed counts and every exact slot.
DO $$ BEGIN
 IF EXISTS (
   (SELECT to_jsonb(r) FROM public.rooms r EXCEPT SELECT to_jsonb(r) FROM email_rooms_before r)
   UNION ALL
   (SELECT to_jsonb(r) FROM email_rooms_before r EXCEPT SELECT to_jsonb(r) FROM public.rooms r)
 ) THEN RAISE EXCEPTION 'Room inventory changed'; END IF;
 IF EXISTS (
   (SELECT to_jsonb(r)-'Email' FROM public.registrations r
    EXCEPT SELECT to_jsonb(r)-'Email' FROM email_registrations_before r)
   UNION ALL
   (SELECT to_jsonb(r)-'Email' FROM email_registrations_before r
    EXCEPT SELECT to_jsonb(r)-'Email' FROM public.registrations r)
 ) THEN RAISE EXCEPTION 'Registration keys or internal relationships changed'; END IF;
 IF EXISTS (
   WITH before_rows AS (
     SELECT to_jsonb(a)-ARRAY['Mem 1','Mem 2','Mem 3','Mem 4','Mem 5'] AS data
     FROM email_allocations_before a
   ), after_rows AS (
     SELECT to_jsonb(a)-ARRAY['Mem 1','Mem 2','Mem 3','Mem 4','Mem 5'] AS data
     FROM public.allocations a
   )
   (SELECT data FROM before_rows EXCEPT SELECT data FROM after_rows)
   UNION ALL (SELECT data FROM after_rows EXCEPT SELECT data FROM before_rows)
 ) THEN RAISE EXCEPTION 'Allocation rows or room identifiers changed'; END IF;
 IF EXISTS (
   WITH after_slots AS (
     SELECT a."Hostel Name" AS hostel,a."Room Number" AS room,m.slot,m.email
     FROM public.allocations a CROSS JOIN LATERAL
     unnest(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"])
     WITH ORDINALITY m(email,slot)
   )
   SELECT FROM email_slots_before b FULL JOIN after_slots a USING(hostel,room,slot)
   WHERE b.hostel IS NULL OR a.hostel IS NULL OR b.email IS DISTINCT FROM a.email
 ) THEN RAISE EXCEPTION 'Exact member-slot mapping changed'; END IF;
 IF EXISTS (
   SELECT FROM email_bed_counts_before b FULL JOIN (
     SELECT a."Hostel Name" AS hostel,a."Room Number" AS room,
       count(*) FILTER (WHERE m.email IS NOT NULL) AS occupied
     FROM public.allocations a CROSS JOIN LATERAL
     unnest(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"]) m(email)
     GROUP BY a."Hostel Name",a."Room Number"
   ) a USING(hostel,room)
   WHERE b.hostel IS NULL OR a.hostel IS NULL OR b.occupied IS DISTINCT FROM a.occupied
 ) THEN RAISE EXCEPTION 'Occupied bed counts changed'; END IF;
END $$;

-- Keep the existing emergency census interface, now describing email member cells.
-- No stored DR snapshots are rewritten. CREATE OR REPLACE preserves function grants.
DO $$ BEGIN
 IF to_regprocedure('public.dr_census()') IS NOT NULL THEN
   EXECUTE $ddl$
   CREATE OR REPLACE FUNCTION public.dr_census() RETURNS jsonb
   LANGUAGE sql STABLE SET search_path=pg_catalog AS $body$
     SELECT jsonb_build_object(
       'rooms',coalesce((SELECT jsonb_agg(jsonb_build_array("Hostel Name","Room Number","Hostel Type",
         least("Capacity","Bed",5),"Cleaning" AND "Lock Put") ORDER BY "Hostel Name","Room Number")
         FROM public.rooms),'[]'::jsonb),
       'groups',coalesce((SELECT jsonb_agg(jsonb_build_array(r."Email",r."Total Males",r."Total Females",leader."Email")
         ORDER BY r."Payment ID") FROM public.registrations r
         LEFT JOIN public.registrations leader ON leader."Payment ID"=r."Merged Into"
         WHERE r."Email" IS NOT NULL),'[]'::jsonb),
       'ready',coalesce((SELECT lower(value) IN ('1','true','yes') FROM public.app_settings
         WHERE key='only_ready_rooms'),true));
   $body$;
   $ddl$;
 END IF;
END $$;

-- Re-publish through existing Sheets workers only. No notification queue inserts.
-- All workers must remain stopped: coalesce duplicate active jobs, retain one
-- canonical pending job per kind, and invalidate any stale claim tokens.
DO $$ DECLARE k text; keeper integer; payload_text text; BEGIN
 IF to_regclass('public.sheet_sync_queue') IS NOT NULL THEN
   EXECUTE 'LOCK TABLE public.sheet_sync_queue IN ACCESS EXCLUSIVE MODE';
   -- These pending legacy retry intents are replaced by the full jobs below.
   EXECUTE 'DELETE FROM public.sheet_sync_queue WHERE kind IN '
           '(''allocations'',''allotted_rooms'',''registrations'')';
 END IF;
 FOREACH k IN ARRAY ARRAY['allocations','allotted_rooms','registrations'] LOOP
   SELECT min(id) INTO keeper FROM public.sheet_sync_outbox
   WHERE kind=k AND status IN ('pending','processing','failed');
   payload_text := NULL;
   IF k='registrations' THEN
     SELECT coalesce(json_agg("Payment ID" ORDER BY "Payment ID"),'[]'::json)::text
     INTO payload_text FROM public.registrations WHERE "Email" IS NOT NULL;
   END IF;
   IF keeper IS NULL THEN
     INSERT INTO public.sheet_sync_outbox(job_key,kind,payload,status)
     VALUES (k,k,payload_text,'pending');
   ELSE
     DELETE FROM public.sheet_sync_outbox
     WHERE kind=k AND status IN ('pending','processing','failed') AND id<>keeper;
     UPDATE public.sheet_sync_outbox SET job_key=k,payload=payload_text,status='pending',
       attempts=0,next_run_at=now(),locked_at=NULL,worker_id=NULL,claim_token=NULL,
       last_error=NULL,updated_at=now() WHERE id=keeper;
   END IF;
 END LOOP;
END $$;
INSERT INTO public.sync_state(key,version) VALUES ('allotments',1),('outbox_seq',1)
ON CONFLICT(key) DO UPDATE SET version=public.sync_state.version+1,updated_at=now();
SET CONSTRAINTS ALL IMMEDIATE;
COMMIT;
