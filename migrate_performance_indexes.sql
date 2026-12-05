-- Idempotent performance indexes for Techfest Hospitality (Supabase / PostgreSQL)
-- Safe to run on live databases; uses IF NOT EXISTS.

CREATE INDEX IF NOT EXISTS idx_registrations_lower_email
    ON public.registrations (LOWER("Email"));

CREATE INDEX IF NOT EXISTS idx_registrations_merged_into
    ON public.registrations ("Merged Into");

CREATE INDEX IF NOT EXISTS idx_rooms_type_ready
    ON public.rooms ("Hostel Type", "Cleaning", "Lock Put");

CREATE INDEX IF NOT EXISTS idx_allocations_mem1 ON public.allocations ("Mem 1");
CREATE INDEX IF NOT EXISTS idx_allocations_mem2 ON public.allocations ("Mem 2");
CREATE INDEX IF NOT EXISTS idx_allocations_mem3 ON public.allocations ("Mem 3");
CREATE INDEX IF NOT EXISTS idx_allocations_mem4 ON public.allocations ("Mem 4");
CREATE INDEX IF NOT EXISTS idx_allocations_mem5 ON public.allocations ("Mem 5");

CREATE INDEX IF NOT EXISTS idx_allotment_logs_updated_at
    ON public.allotment_logs (updated_at DESC);
