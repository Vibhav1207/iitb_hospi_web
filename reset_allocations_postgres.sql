-- Empties all allotted room data so every booking starts un-allotted (0).
DELETE FROM public.allocations;
DELETE FROM public.allotment_logs;

-- Uncomment the next line if you also want to undo all app group merges (unlock all QRs):
-- UPDATE public.registrations SET "Merged Into" = NULL;

SELECT COUNT(*) AS allocations_left FROM public.allocations;
