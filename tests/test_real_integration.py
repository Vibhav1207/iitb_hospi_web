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


if __name__ == "__main__":
    unittest.main(verbosity=2)
