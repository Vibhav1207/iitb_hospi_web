"""Readiness only: no imports of app, no workers, no external service calls."""
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from deployment.aws.runtime import validate_environment
validate_environment()
import psycopg
with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")
        if cur.fetchone() != (False, False):
            raise RuntimeError("Application role must not be superuser or BYPASSRLS")
        required = ["registrations", "rooms", "allocations", "app_settings", "allotment_logs",
                    "allotment_history", "sync_state", "sheet_sync_outbox", "sync_watermarks",
                    "webhook_nonces", "allocation_requests", "allocation_counter_intents",
                    "counter_displays", "allocation_email_outbox", "allocation_whatsapp_outbox"]
        if os.environ.get("BULK_ALLOT_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on"):
            required.extend(["bulk_allot_jobs", "bulk_allot_items"])
        for table in required:
            cur.execute("SELECT to_regclass(%s)", ("public."+table,))
            if cur.fetchone()[0] is None:
                raise RuntimeError("Missing required table: " + table)
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                cur.execute("SELECT has_table_privilege(current_user,%s,%s)", ("public."+table, privilege))
                if not cur.fetchone()[0]:
                    raise RuntimeError("Missing application table privileges: " + table)
        cur.execute("SELECT to_regclass('public.dr_control')")
        if cur.fetchone()[0]:
            cur.execute("SELECT mode FROM public.dr_control WHERE singleton")
            if cur.fetchone() != ("NORMAL",):
                raise RuntimeError("Restored DR authority is not NORMAL; reconcile before startup")
print("AWS environment and basic database readiness passed (not full acceptance)")
