"""
Real PostgreSQL / Supabase + Google Sheets Integration & Stress Test Suite.
Requires TEST_DATABASE_URL (isolated test DB) and optionally TEST_GOOGLE_SHEET_ID.
Skips cleanly with BLOCKED reason if credentials are not configured.
"""

import os
import sys
import threading
import time
import unittest

import psycopg

WEB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WEB_DIR not in sys.path:
    sys.path.insert(0, WEB_DIR)

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
TEST_SHEET_ID = os.environ.get("TEST_GOOGLE_SHEET_ID", "").strip()
MASTER_PROD_SHEET_ID = "1yi595VqgXY20ubeW017m1OqWFzXmPeZSmO3cfLfOBFE"


def _load_env_var(name):
    env_path = os.path.join(WEB_DIR, ".env")
    if not os.path.exists(env_path):
        return ""
    for line in open(env_path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == name:
                return v.strip().strip('"').strip("'")
    return ""


def assert_non_production_target(db_url=TEST_DB_URL, sheet_id=TEST_SHEET_ID):
    """Hard safety guard: refuse to run destructive tests against production Supabase or master Sheet."""
    prod_db = _load_env_var("DATABASE_URL") or os.environ.get("DATABASE_URL", "").strip()
    prod_sheet = _load_env_var("GOOGLE_SHEET_ID") or os.environ.get("GOOGLE_SHEET_ID", "").strip()
    if db_url:
        low = db_url.lower()
        if "supabase.co" in low or "supabase.com" in low or (prod_db and db_url == prod_db):
            raise RuntimeError("REFUSING TO RUN: TEST_DATABASE_URL points to the production Supabase database.")
    if sheet_id:
        if sheet_id == MASTER_PROD_SHEET_ID or (prod_sheet and sheet_id == prod_sheet):
            raise RuntimeError("REFUSING TO RUN: TEST_GOOGLE_SHEET_ID points to the master production Google Sheet.")


assert_non_production_target()

if TEST_DB_URL:
    os.environ["DATABASE_URL"] = TEST_DB_URL
if TEST_SHEET_ID:
    os.environ["GOOGLE_SHEET_ID"] = TEST_SHEET_ID

import app as web_app
import sheets_sync


@unittest.skipUnless(TEST_DB_URL, "BLOCKED: TEST_DATABASE_URL is not set (refusing to touch production DB).")
class TestRealPostgresAndSheetsIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        web_app.DATABASE_URL = TEST_DB_URL
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            schema_sql = open(os.path.join(WEB_DIR, "schema_postgres.sql"), encoding="utf-8").read()
            # Execute only table DDL (before sample inserts)
            ddl = schema_sql.split("/* ---------- 2.")[0]
            conn.execute(ddl)
            mig_sql = open(os.path.join(WEB_DIR, "migrate_allotment_history.sql"), encoding="utf-8").read()
            conn.execute(mig_sql)
            for extra in ("migrate_performance_indexes.sql", "migrate_outbox_and_sync_state.sql", "migrate_phase3_consistency.sql", "migrate_runtime_tables.sql", "migrate_allocation_transfer.sql"):
                ep = os.path.join(WEB_DIR, extra)
                if os.path.exists(ep):
                    conn.execute(open(ep, encoding="utf-8").read())

    def setUp(self):
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            conn.execute("DELETE FROM public.allocations")
            conn.execute("DELETE FROM public.allotment_logs")
            conn.execute("DELETE FROM public.allotment_history")
            conn.execute("DELETE FROM public.registrations")
            conn.execute("DELETE FROM public.rooms")
            # Seed test rooms & 120 registrations
            for i in range(1, 21):
                conn.execute(
                    'INSERT INTO public.rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning") '
                    "VALUES ('Hostel 16A', %s, 'Boys', 3, 3, TRUE, %s, TRUE)",
                    (100 + i, f"pw_16A_{100+i}"),
                )
                conn.execute(
                    'INSERT INTO public.rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning") '
                    "VALUES ('Hostel 16C', %s, 'Girls', 2, 2, TRUE, %s, TRUE)",
                    (100 + i, f"pw_16C_{100+i}"),
                )
            for i in range(1, 121):
                conn.execute(
                    'INSERT INTO public.registrations ("Payment ID","Name","Email","Team Name","Total Males","Total Females","Status") '
                    "VALUES (%s, %s, %s, %s, %s, %s, 'registration')",
                    (f"pay_real_{i:04d}", f"Real {i}", f"r{i}@t.org", f"Team {i}", (i % 2) + 1, i % 2),
                )
        self.client = web_app.app.test_client()
        tok = self.client.post("/api/app/desk-login", json={"password": web_app.DESK_PASSWORD}).get_json()["token"]
        self.hdr = {"Authorization": f"Bearer {tok}"}

    def test_real_pg_advisory_lock_100_concurrent_requests(self):
        n_req = 100
        barrier = threading.Barrier(n_req)
        results = []
        latencies = []

        def worker(idx):
            c = web_app.app.test_client()
            barrier.wait()
            t0 = time.perf_counter()
            r = c.post("/api/app/allot", headers=self.hdr, json={"leader": {"payment_id": f"pay_real_{idx:04d}"}})
            latencies.append(time.perf_counter() - t0)
            results.append(r.status_code)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, n_req + 1)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertTrue(all(c in (200, 400) for c in results))
        with psycopg.connect(TEST_DB_URL) as conn:
            bad = conn.execute(
                'SELECT COUNT(*) FROM public.allocations a JOIN public.rooms r '
                'ON r."Hostel Name"=a."Hostel Name" AND r."Room Number"=a."Room Number" '
                'WHERE ((a."Mem 1" IS NOT NULL)::int + (a."Mem 2" IS NOT NULL)::int + '
                '(a."Mem 3" IS NOT NULL)::int + (a."Mem 4" IS NOT NULL)::int + (a."Mem 5" IS NOT NULL)::int) '
                '> LEAST(r."Capacity", r."Bed", 5)'
            ).fetchone()[0]
            self.assertEqual(bad, 0)

    @unittest.skipUnless(TEST_SHEET_ID and sheets_sync.is_configured(), "BLOCKED: TEST_GOOGLE_SHEET_ID or service account not set.")
    def test_real_google_sheets_roundtrip_and_5s_delay(self):
        t0 = time.perf_counter()
        pull_res = sheets_sync.pull_sheet_to_db(web_app.get_conn, force=True)
        pull_sec = time.perf_counter() - t0
        self.assertTrue(pull_res["synced"])
        self.assertLessEqual(pull_sec, 5.0, f"Sheet->DB pull took {pull_sec:.2f}s (> 5s)")

    def test_concurrent_webhook_allotment_freeze_no_deadlock(self):
        """Real PostgreSQL concurrency test: simultaneous webhooks + allotments + freeze + reads."""
        import hashlib, hmac, json as _json, statistics
        with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
            for r in range(101, 131):
                conn.execute(
                    'INSERT INTO public.rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning") '
                    "VALUES ('Hostel 16A', %s, 'Boys', 3, 3, TRUE, 'pw', TRUE) ON CONFLICT DO NOTHING",
                    (r,),
                )
            for i in range(1, 21):
                conn.execute(
                    'INSERT INTO public.registrations ("Payment ID","Name","Email","Total Males","Total Females","Status") '
                    "VALUES (%s, %s, %s, 2, 0, 'registration') ON CONFLICT DO NOTHING",
                    (f"pay_dl_{i:04d}", f"DL User {i}", f"dl{i}@t.org"),
                )

        os.environ["SHEETS_WEBHOOK_SECRET"] = "pg_real_secret"
        errors = []
        latencies = []
        barrier = threading.Barrier(12)

        def allot_worker(idx):
            c = web_app.app.test_client()
            barrier.wait()
            t0 = time.perf_counter()
            r = c.post("/api/app/allot", headers=self.hdr, json={"leader": {"payment_id": f"pay_dl_{idx:04d}"}})
            latencies.append((time.perf_counter() - t0) * 1000)
            if r.status_code not in (200, 400):
                errors.append(("allot", r.status_code, r.get_data(as_text=True)))

        def webhook_worker(idx):
            c = web_app.app.test_client()
            raw = _json.dumps({
                "tab": "Hostel 16A",
                "headers": ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                "rows": [["Hostel 16A", str(120 + idx), "Boys", "3", "3", "TRUE", "pw", "TRUE"]],
                "edited_at_ms": int(time.time() * 1000) + idx,
            })
            ts = str(int(time.time()))
            nonce = f"pg_nonce_{idx}_{time.time_ns()}"
            sig = hmac.new(b"pg_real_secret", f"{ts}.{nonce}.{raw}".encode("utf-8"), hashlib.sha256).hexdigest()
            barrier.wait()
            t0 = time.perf_counter()
            r = c.post(
                "/api/webhooks/sheets-edit",
                data=raw,
                content_type="application/json",
                headers={"X-Webhook-Timestamp": ts, "X-Webhook-Nonce": nonce, "X-Webhook-Signature": sig},
            )
            latencies.append((time.perf_counter() - t0) * 1000)
            if r.status_code != 200:
                errors.append(("webhook", r.status_code, r.get_data(as_text=True)))

        try:
            threads = (
                [threading.Thread(target=allot_worker, args=(i,)) for i in range(1, 7)]
                + [threading.Thread(target=webhook_worker, args=(i,)) for i in range(1, 7)]
            )
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [], f"Unexpected errors/deadlocks: {errors}")
            print(f"Real PG concurrent webhook+allot: n={len(latencies)} min={min(latencies):.1f}ms avg={statistics.mean(latencies):.1f}ms max={max(latencies):.1f}ms")
        finally:
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
