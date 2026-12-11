\set ON_ERROR_STOP on
-- TARGET ONLY, after restore/initialization, as database administrator.
-- hospi_owner owns application objects; login has data privileges, no DDL/ownership.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE hospi TO hospi_app;
GRANT USAGE ON SCHEMA public TO hospi_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO hospi_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO hospi_app;
-- DR remains read-only to the runtime login while the feature is excluded (if DR tables exist).
DO $$
DECLARE
  tbl text;
BEGIN
  FOREACH tbl IN ARRAY ARRAY['dr_control', 'dr_history', 'dr_baseline', 'dr_conflicts', 'dr_manual_sessions', 'dr_monitor'] LOOP
    IF to_regclass('public.' || tbl) IS NOT NULL THEN
      EXECUTE format('REVOKE INSERT, UPDATE, DELETE ON public.%I FROM hospi_app', tbl);
    END IF;
  END LOOP;
END $$;
DO $$ DECLARE t record; BEGIN
 FOR t IN SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname='public' AND c.relkind='r' AND c.relrowsecurity LOOP
   IF NOT EXISTS (SELECT FROM pg_policies WHERE schemaname='public' AND tablename=t.relname AND policyname='hospi_backend') THEN
     EXECUTE format('CREATE POLICY hospi_backend ON public.%I TO hospi_app USING (true) WITH CHECK (true)',t.relname);
   END IF;
 END LOOP;
END $$;
-- There is no externally accessible RPC role in AWS. Keep dormant DR functions restricted if present.
DO $$
BEGIN
  IF to_regprocedure('public.dr_prepare_manual(text)') IS NOT NULL THEN
    REVOKE ALL ON FUNCTION public.dr_prepare_manual(text) FROM PUBLIC, hospi_app;
  END IF;
  IF to_regprocedure('public.dr_census()') IS NOT NULL THEN
    REVOKE ALL ON FUNCTION public.dr_census() FROM PUBLIC, hospi_app;
  END IF;
END $$;
