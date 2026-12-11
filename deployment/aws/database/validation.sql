\set ON_ERROR_STOP on
-- Read-only; capture protected source and target output and compare.
SELECT format('SELECT %L AS table_name,count(*) AS rows FROM %I.%I;',tablename,schemaname,tablename)
FROM pg_tables WHERE schemaname='public' ORDER BY tablename
\gexec
SELECT count(*) AS orphan_rooms FROM public.allocations a LEFT JOIN public.rooms r
ON (a."Hostel Name",a."Room Number")=(r."Hostel Name",r."Room Number") WHERE r."Hostel Name" IS NULL;
WITH occupants AS (
 SELECT x.pid FROM public.allocations a CROSS JOIN LATERAL
 unnest(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"]) x(pid) WHERE x.pid IS NOT NULL
) SELECT count(*) AS orphan_occupants FROM occupants o LEFT JOIN public.registrations r ON r."Payment ID"=o.pid WHERE r."Payment ID" IS NULL;
SELECT count(*) AS invalid_merges FROM public.registrations r LEFT JOIN public.registrations leader ON leader."Payment ID"=r."Merged Into"
WHERE r."Merged Into" IS NOT NULL AND (leader."Payment ID" IS NULL OR r."Merged Into"=r."Payment ID");
SELECT count(*) AS over_capacity_rooms FROM public.allocations a JOIN public.rooms r
ON (a."Hostel Name",a."Room Number")=(r."Hostel Name",r."Room Number")
WHERE num_nonnulls(a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5") > greatest(0,least(r."Capacity",r."Bed",5));
-- Repeated IDs represent multiple members of a booking, not duplicate assignments.
WITH actual AS (
 SELECT x.pid,count(*) beds FROM public.allocations a CROSS JOIN LATERAL
 unnest(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"]) x(pid) WHERE x.pid IS NOT NULL GROUP BY x.pid
) SELECT count(*) AS mismatched_member_counts FROM actual a JOIN public.registrations r ON r."Payment ID"=a.pid
WHERE a.beds <> r."Total Males"+r."Total Females";
SELECT status,count(*) FROM public.sheet_sync_outbox GROUP BY status;
SELECT state,count(*) FROM public.allocation_requests GROUP BY state;
SELECT counter_id,state,version FROM public.counter_displays ORDER BY counter_id;
SELECT mode,generation,checkpoint FROM public.dr_control WHERE singleton;
SELECT n.nspname,c.relname,con.conname FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid
JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT con.convalidated;
SELECT format('SELECT %L AS sequence,last_value,is_called,(SELECT max(%I) FROM %I.%I) AS column_max FROM %I.%I;',
 s.relname,a.attname,nt.nspname,t.relname,ns.nspname,s.relname)
FROM pg_class s JOIN pg_namespace ns ON ns.oid=s.relnamespace
JOIN pg_depend d ON d.objid=s.oid AND d.deptype IN ('a','i')
JOIN pg_class t ON t.oid=d.refobjid JOIN pg_namespace nt ON nt.oid=t.relnamespace
JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=d.refobjsubid
WHERE s.relkind='S' AND ns.nspname='public'
\gexec
