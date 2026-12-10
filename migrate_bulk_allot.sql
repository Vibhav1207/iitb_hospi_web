BEGIN;
CREATE TABLE IF NOT EXISTS public.bulk_allot_jobs (
 id uuid PRIMARY KEY, request_id text NOT NULL UNIQUE, mode text NOT NULL CHECK(mode IN ('standard','simple')),
 notifications text NOT NULL CHECK(notifications IN ('immediate','deferred')),
 status text NOT NULL CHECK(status IN ('running','paused','completed','cancelled')),
 reason text NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
 verified_at timestamptz, actor text NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS bulk_allot_one_active ON public.bulk_allot_jobs ((true)) WHERE status IN ('running','paused');
CREATE TABLE IF NOT EXISTS public.bulk_allot_items (
 job_id uuid NOT NULL REFERENCES public.bulk_allot_jobs(id), ordinal bigint NOT NULL, payment_id text NOT NULL,
 status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','allocated','capacity','invalid','failed','existing')),
 boys integer NOT NULL DEFAULT 0,girls integer NOT NULL DEFAULT 0,error text,history_id bigint,
 PRIMARY KEY(job_id,payment_id),UNIQUE(job_id,ordinal)
);
CREATE INDEX IF NOT EXISTS bulk_allot_pending ON public.bulk_allot_items(job_id,ordinal) WHERE status='pending';
CREATE TABLE IF NOT EXISTS public.bulk_allot_checkins (
 payment_id text PRIMARY KEY,job_id uuid NOT NULL REFERENCES public.bulk_allot_jobs(id),history_id bigint NOT NULL,
 deferred boolean NOT NULL, checked_in_at timestamptz, counter_id integer
);
CREATE OR REPLACE FUNCTION public.bulk_allot_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE job uuid;
BEGIN
 -- Serialize with job creation as well as every existing canonical writer.
 PERFORM pg_advisory_xact_lock(hashtext('hospi_allot'));
 SELECT id INTO job FROM public.bulk_allot_jobs WHERE status IN ('running','paused');
 IF job IS NOT NULL AND current_setting('hospi.bulk_job',true) IS DISTINCT FROM job::text THEN
  RAISE EXCEPTION 'Allot All active: allocation mutations are paused' USING ERRCODE='55000';
 END IF;
 RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS bulk_allot_allocations ON public.allocations;
CREATE TRIGGER bulk_allot_allocations BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.allocations FOR EACH STATEMENT EXECUTE FUNCTION public.bulk_allot_guard();
CREATE OR REPLACE FUNCTION public.bulk_allot_merge_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW."Merged Into" IS DISTINCT FROM OLD."Merged Into" THEN PERFORM public.bulk_allot_guard(); END IF;
 RETURN NEW;
END $$;
-- A trigger function cannot be called directly: use the same gate in the row trigger.
CREATE OR REPLACE FUNCTION public.bulk_allot_merge_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE job uuid;
BEGIN
 IF NEW."Merged Into" IS DISTINCT FROM OLD."Merged Into" THEN
  PERFORM pg_advisory_xact_lock(hashtext('hospi_allot'));
  SELECT id INTO job FROM public.bulk_allot_jobs WHERE status IN ('running','paused');
  IF job IS NOT NULL AND current_setting('hospi.bulk_job',true) IS DISTINCT FROM job::text THEN
   RAISE EXCEPTION 'Allot All active: merges are paused' USING ERRCODE='55000';
  END IF;
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS bulk_allot_merges ON public.registrations;
CREATE TRIGGER bulk_allot_merges BEFORE UPDATE ON public.registrations FOR EACH ROW WHEN (OLD."Merged Into" IS DISTINCT FROM NEW."Merged Into") EXECUTE FUNCTION public.bulk_allot_merge_guard();
COMMIT;
