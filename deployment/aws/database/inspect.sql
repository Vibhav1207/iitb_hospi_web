\set ON_ERROR_STOP on
SELECT version();
SELECT nspname, pg_get_userbyid(nspowner) owner FROM pg_namespace ORDER BY 1;
SELECT n.nspname,c.relname,c.relkind,pg_get_userbyid(c.relowner) owner,c.relrowsecurity,c.relforcerowsecurity
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' ORDER BY 1,2;
SELECT table_schema,table_name,column_name,data_type,is_nullable,column_default
FROM information_schema.columns WHERE table_schema='public' ORDER BY table_name,ordinal_position;
SELECT schemaname,tablename,indexname,indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY 2,3;
SELECT conrelid::regclass,conname,contype,convalidated,pg_get_constraintdef(oid)
FROM pg_constraint WHERE connamespace='public'::regnamespace ORDER BY 1,2;
SELECT p.oid::regprocedure,pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig
FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' ORDER BY 1;
SELECT tgrelid::regclass,tgname,tgenabled,pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1,2;
SELECT extname,extversion,extnamespace::regnamespace FROM pg_extension;
SELECT rolname,rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,rolbypassrls FROM pg_roles ORDER BY 1;
SELECT * FROM pg_policies WHERE schemaname='public';
SELECT grantee,table_schema,table_name,privilege_type FROM information_schema.role_table_grants WHERE table_schema='public';
SELECT * FROM information_schema.role_routine_grants WHERE routine_schema='public';
SELECT schemaname,sequencename,sequenceowner,data_type,last_value FROM pg_sequences WHERE schemaname='public';
SELECT to_regclass('public.sheet_sync_queue') AS legacy_queue;
