-- Apply once with the application and workers stopped, before running the email allotment code.
-- No allocation rows or registration keys are deleted.
-- Existing registration keys, merge links, logs, and notification relationships stay intact.
BEGIN;
-- Validate deferred foreign keys and DR expiry triggers before subsequent DDL.
SET CONSTRAINTS ALL IMMEDIATE;
SELECT pg_advisory_xact_lock(hashtext('hospi_allot'));
LOCK TABLE public.registrations, public.allocations IN ACCESS EXCLUSIVE MODE;
-- Serialize enqueue/coalescing with existing claims and pending jobs.
LOCK TABLE public.sheet_sync_outbox IN SHARE ROW EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (
        SELECT lower(btrim("Email")) FROM public.registrations
        WHERE nullif(btrim("Email"), '') IS NOT NULL
        GROUP BY lower(btrim("Email")) HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'Duplicate registered emails: resolve these before migration';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.allocations a
        CROSS JOIN LATERAL unnest(ARRAY[a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5"]) AS member(pid)
        LEFT JOIN public.registrations r ON r."Payment ID" = member.pid
        WHERE member.pid IS NOT NULL AND nullif(btrim(r."Email"), '') IS NULL
    ) THEN
        RAISE EXCEPTION 'An allocated participant lacks a registered email: migration cancelled';
    END IF;
END $$;

CREATE TEMP TABLE allocation_email_migration_snapshot ON COMMIT DROP AS
SELECT a."Hostel Name", a."Room Number",
       num_nonnulls(a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5") AS occupied_beds,
       ARRAY(SELECT nullif(lower(btrim(r."Email")), '')
             FROM unnest(ARRAY[a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5"])
                  WITH ORDINALITY AS member(pid, slot_index)
             LEFT JOIN public.registrations r ON r."Payment ID" = member.pid
             ORDER BY member.slot_index) AS expected_members
FROM public.allocations a;

-- Only member foreign keys change their target; the room foreign key is retained.
DO $$
DECLARE fk record;
BEGIN
    FOR fk IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'public.allocations'::regclass AND contype = 'f'
          AND confrelid = 'public.registrations'::regclass
          AND cardinality(conkey) = 1
          AND conkey[1] IN (SELECT attnum FROM pg_attribute
                            WHERE attrelid = 'public.allocations'::regclass
                              AND attname IN ('Mem 1','Mem 2','Mem 3','Mem 4','Mem 5'))
    LOOP
        EXECUTE format('ALTER TABLE public.allocations DROP CONSTRAINT %I', fk.conname);
    END LOOP;
END $$;

-- New sheet registrations use email in the existing key column. Widen only
-- identifier columns that can consequently receive a registered email.
DO $$
DECLARE col record;
BEGIN
    FOR col IN
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND data_type = 'character varying'
          AND character_maximum_length < 150
          AND ((table_name = 'registrations' AND column_name IN ('Payment ID', 'Merged Into'))
               OR (table_name IN ('allotment_logs', 'allotment_history', 'allocation_email_outbox', 'allocation_whatsapp_outbox')
                   AND column_name = 'payment_id')
               OR (table_name = 'allocations' AND column_name IN ('Mem 1','Mem 2','Mem 3','Mem 4','Mem 5')))
    LOOP
        EXECUTE format('ALTER TABLE public.%I ALTER COLUMN %I TYPE varchar(150)', col.table_name, col.column_name);
    END LOOP;
END $$;

UPDATE public.registrations SET "Email" = nullif(lower(btrim("Email")), '')
WHERE "Email" IS NOT NULL;
ALTER TABLE public.registrations ADD CONSTRAINT registrations_email_key UNIQUE ("Email");

DO $$
DECLARE member_col text;
BEGIN
    FOREACH member_col IN ARRAY ARRAY['Mem 1','Mem 2','Mem 3','Mem 4','Mem 5'] LOOP
        EXECUTE format('UPDATE public.allocations a SET %1$I = r."Email" FROM public.registrations r WHERE a.%1$I = r."Payment ID"', member_col);
        EXECUTE format('ALTER TABLE public.allocations ADD CONSTRAINT %I FOREIGN KEY (%I) REFERENCES public.registrations("Email") ON UPDATE CASCADE',
                       'allocations_' || replace(member_col, ' ', '_') || '_email_fkey', member_col);
    END LOOP;
END $$;

DO $$
BEGIN
    IF (SELECT count(*) FROM public.allocations) <>
       (SELECT count(*) FROM allocation_email_migration_snapshot)
       OR EXISTS (
           SELECT 1 FROM allocation_email_migration_snapshot s
           FULL JOIN public.allocations a USING ("Hostel Name", "Room Number")
           WHERE a."Hostel Name" IS NULL OR s."Hostel Name" IS NULL
              OR s.occupied_beds <> num_nonnulls(a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5")
              OR s.expected_members IS DISTINCT FROM ARRAY[a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5"]::text[]
       ) THEN
        RAISE EXCEPTION 'Allocation rows, occupied beds, or member mappings changed unexpectedly';
    END IF;
END $$;

-- Re-publish the converted member cells through the existing durable outbox.
-- This also fences pulls until the old sheet allocation snapshot is replaced.
INSERT INTO public.sync_state (key, version)
VALUES ('allotments', 2), ('outbox_seq', 2)
ON CONFLICT (key) DO UPDATE SET version = sync_state.version + 1, updated_at = now();
DO $$
DECLARE kind_name text; existing_id integer; registration_payload text;
BEGIN
    FOREACH kind_name IN ARRAY ARRAY['allocations', 'allotted_rooms', 'registrations'] LOOP
        SELECT id INTO existing_id FROM public.sheet_sync_outbox
        WHERE job_key = kind_name AND status IN ('pending', 'failed')
        ORDER BY id DESC LIMIT 1;
        registration_payload := NULL;
        IF kind_name = 'registrations' THEN
            -- Preserve queued targets as well as all currently registered keys.
            SELECT coalesce(json_agg(target ORDER BY target), '[]'::json)::text
            INTO registration_payload
            FROM (
                SELECT "Payment ID" AS target FROM public.registrations
                UNION
                SELECT json_array_elements_text(coalesce(payload, '[]')::json)
                FROM public.sheet_sync_outbox WHERE id = existing_id
            ) targets;
        END IF;
        IF existing_id IS NULL THEN
            INSERT INTO public.sheet_sync_outbox (job_key, kind, payload, status)
            VALUES (kind_name, kind_name, registration_payload, 'pending');
        ELSE
            UPDATE public.sheet_sync_outbox
            SET status = 'pending', next_run_at = now(), updated_at = now(),
                payload = CASE WHEN kind_name = 'registrations' THEN registration_payload ELSE payload END
            WHERE id = existing_id;
        END IF;
    END LOOP;
END $$;
COMMIT;
