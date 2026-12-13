-- READ ONLY. Save output with a pg_dump --schema-only and full restorable backup.
-- Prepared only; not executed by the agent.
SELECT n.nspname AS schema,c.relname,a.attname,format_type(a.atttypid,a.atttypmod) AS type,
       a.attnotnull,a.attidentity,a.attgenerated,pg_get_expr(d.adbin,d.adrelid) AS default_expression
FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
WHERE n.nspname='public' AND a.attname IN ('Room Number','room_number','room_no')
ORDER BY 1,2,3;

SELECT c.conrelid::regclass AS relation,c.conname,c.contype,c.convalidated,
       pg_get_constraintdef(c.oid) AS definition
FROM pg_constraint c WHERE c.conrelid IN ('public.rooms'::regclass,'public.allocations'::regclass)
OR c.confrelid IN ('public.rooms'::regclass,'public.allocations'::regclass)
ORDER BY 1,2;

SELECT i.indrelid::regclass AS relation,pg_get_indexdef(i.indexrelid) AS definition,
       i.indisvalid,i.indisunique,i.indisprimary
FROM pg_index i WHERE i.indrelid IN ('public.rooms'::regclass,'public.allocations'::regclass);

SELECT DISTINCT v.oid::regclass AS dependent_view,v.relkind,
       pg_get_viewdef(v.oid,true) AS definition,v.relowner::regrole AS owner,v.relacl,v.reloptions
FROM pg_depend d JOIN pg_rewrite w ON d.classid='pg_rewrite'::regclass AND w.oid=d.objid
JOIN pg_class v ON v.oid=w.ev_class
WHERE d.refobjid IN ('public.rooms'::regclass,'public.allocations'::regclass)
AND v.relkind IN ('v','m');

SELECT p.oid::regprocedure AS function,p.proowner::regrole AS owner,p.proacl,
       pg_get_functiondef(p.oid) AS definition
FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
WHERE n.nspname='public' AND p.prokind IN ('f','p')
AND (p.prosrc LIKE '%Room Number%' OR p.prosrc LIKE '%room_number%' OR p.prosrc LIKE '%room_no%');

SELECT tgrelid::regclass AS relation,tgname,pg_get_triggerdef(oid) AS definition
FROM pg_trigger WHERE tgrelid IN ('public.rooms'::regclass,'public.allocations'::regclass)
AND NOT tgisinternal;

SELECT 'rooms' AS relation,count(*) AS rows FROM public.rooms
UNION ALL SELECT 'allocations',count(*) FROM public.allocations;
SELECT a."Hostel Name",a."Room Number",m.slot,m.member
FROM public.allocations a CROSS JOIN LATERAL
unnest(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"])
WITH ORDINALITY m(member,slot) ORDER BY 1,2,3;

-- Missing-from-Master status cannot be determined from DB names alone. Compare a
-- complete, validated Master snapshot before approving any unallocated cleanup.
SELECT r."Hostel Name",count(*) AS rooms,
       count(*) FILTER (WHERE r.edit_frozen) AS frozen_rooms,
       count(*) FILTER (WHERE a."Room Number" IS NOT NULL) AS allocation_rows
FROM public.rooms r LEFT JOIN public.allocations a USING ("Hostel Name","Room Number")
GROUP BY 1 ORDER BY 1;
