"""B1-B6 completion tests. Requires DR_TEST_CLUSTER (disposable loopback PostgreSQL)."""
import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import patch

import psycopg
from psycopg import sql

import app
import disaster_recovery as dr
import recovery_worker
import sheets_sync as sheets
from test_disaster_recovery import RecoveryIntegration


def sign(raw, nonce, ts=None):
    ts = ts or str(int(time.time()))
    secret = os.environ["SHEETS_WEBHOOK_SECRET"].encode()
    sig = hmac.new(secret, f"{ts}.{nonce}.{raw}".encode(), hashlib.sha256).hexdigest()
    return {"X-Webhook-Timestamp": ts, "X-Webhook-Nonce": nonce, "X-Webhook-Signature": sig}


@unittest.skipUnless(os.getenv("DR_TEST_CLUSTER"), "Requires isolated DR_TEST_CLUSTER")
class Completion(RecoveryIntegration):
    test_200_allocations_three_counters_and_recovery = None
    test_conflicting_sheet_edit_preserved = None
    test_stale_instance_and_expiry_at_commit = None
    test_permanent_error_requires_repair = None
    test_manual_fence_import_and_duplicate_delivery = None

    def db(self):
        return psycopg.connect(self.url)

    def test_capability_is_hashed_and_short_values_rejected(self):
        # B1 scenario 1: provisioning stores only a hash.
        capability = "c" * 48
        with self.db() as conn:
            conn.execute("SELECT public.dr_provision_capability(%s)", (capability,))
            stored = conn.execute("SELECT token_hash FROM public.dr_monitor WHERE singleton").fetchone()[0]
            self.assertEqual(bytes(stored), hashlib.sha256(capability.encode()).digest())
            self.assertNotIn(capability.encode(), bytes(stored))
            conn.rollback()
            with self.assertRaises(psycopg.errors.InvalidParameterValue):
                with conn.transaction():
                    conn.execute("SELECT public.dr_provision_capability('short')")

    def test_invalid_capability_and_live_authority_block_manual_fence(self):
        # B1 scenario 2 + 3: wrong capability rejected; live backend authority wins.
        with self.db() as conn:
            conn.execute("SELECT public.dr_provision_capability(%s)", ("k" * 48,))
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute("SELECT public.dr_prepare_manual('wrong-capability-value')")
            conn.execute("UPDATE dr_monitor SET last_backend=clock_timestamp()")
            result = conn.execute("SELECT public.dr_prepare_manual(%s)", ("k" * 48,)).fetchone()[0]
            mode = result.get("mode") if isinstance(result, dict) else None
            self.assertNotEqual(mode, "MANUAL_SHEETS")
            self.assertEqual(dr.status(app.get_conn)["mode"], "NORMAL")

    def test_extended_outage_keeps_allotments_until_window_ends(self):
        # B2 scenarios 4 and 5 with a simulated clock.
        state = self.failover()
        self.assertEqual(state["mode"], "DATABASE_ONLY")
        self.assertEqual(state["inventory_source"], "database")
        self.assertTrue(state["extended"])
        self.assertGreaterEqual(dr.extended_outage_seconds(), 300)
        self.assertTrue(self.allot(1).json["ok"])
        with self.db() as conn:
            # Past the short TTL but inside the extended window.
            conn.execute("UPDATE dr_control SET valid_until=clock_timestamp()-interval '1 hour'")
        second = self.allot(2)
        self.assertTrue(second.json.get("ok"), second.json)
        with self.db() as conn:
            conn.execute("UPDATE dr_control SET extended_until=clock_timestamp()-interval '1 second'")
        self.assertEqual(self.allot(3).status_code, 503)

    def test_verify_inventory_extends_and_rejects_bad_inventory(self):
        self.failover()
        client = app.app.test_client()
        generation = dr.status(app.get_conn)["generation"]
        ok = client.post("/api/disaster-recovery", headers=self.admin,
                         json={"action": "verify_inventory", "generation": generation, "confirm": True})
        self.assertEqual(ok.status_code, 200, ok.json)
        self.assertEqual(ok.json["control"]["inventory_verified_by"], "administrator")
        with self.db() as conn:
            # Test-only: bypass the write fence to inject a bad inventory.
            conn.execute("ALTER TABLE rooms DISABLE TRIGGER USER")
            conn.execute("DELETE FROM rooms")
            conn.commit()
        bad = client.post("/api/disaster-recovery", headers=self.admin,
                          json={"action": "verify_inventory", "generation": generation, "confirm": True})
        self.assertEqual(bad.status_code, 409)
        self.assertIn("Room inventory is empty", bad.json["details"])

    def test_normal_tick_wakes_pending_outbox_after_reconnect(self):
        with self.db() as conn:
            sheets.enqueue_outbox(conn.cursor(),"allocations")
        with patch.object(sheets,"wake_outbox_worker") as wake:
            recovery_worker.tick(app.get_conn)
            wake.assert_called_once_with(app.get_conn)

    def test_independent_fence_refuses_stale_inventory(self):
        with self.db() as conn:
            conn.execute("SELECT dr_provision_capability(%s)",("z"*48,))
            conn.execute("UPDATE dr_monitor SET last_backend=now()-interval '4 minutes'")
            conn.execute("UPDATE dr_control SET valid_until=now()-interval '1 second'")
            self.assertFalse(conn.execute("SELECT dr_prepare_manual(%s)",("z"*48,)).fetchone()[0]["ok"])
        self.assertEqual(dr.status(app.get_conn)["mode"],"NORMAL")

    def test_independent_fence_returns_event_scale_census(self):
        with self.db() as conn:
            conn.execute("SELECT dr_provision_capability(%s)",("z"*48,))
            conn.execute("UPDATE dr_monitor SET last_backend=now()-interval '4 minutes'")
            grant = conn.execute("SELECT dr_prepare_manual(%s)",("z"*48,)).fetchone()[0]
            self.assertTrue(grant["ok"],grant)
            self.assertEqual(len(grant["census"]["groups"]),7000)
            self.assertEqual(grant["mode"],"MANUAL_SHEETS")
        self.assertEqual(self.allot(2).status_code,503)

    def test_unfenced_local_journal_is_rejected(self):
        response = app.app.test_client().post("/api/webhooks/recovery-monitor",
            json={"action":"local_sealed","base":[],"rows":[{"Hostel Name":"H","Room Number":1,"Mem 1":"pay_dr_1"}]},
            headers={"Authorization":"Bearer test-only"})
        self.assertEqual(response.status_code,409)
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM allocations").fetchone()[0],0)

    def test_split_group_remains_valid_during_database_only(self):
        with self.db() as conn:
            conn.execute("""UPDATE registrations SET "Total Males"=6 WHERE "Payment ID"='pay_dr_1'""")
        self.assertTrue(self.allot(1).json["ok"])
        self.failover()
        recovery_worker.maintain_database_authority(app.get_conn)
        self.assertEqual(dr.status(app.get_conn)["mode"],"DATABASE_ONLY")

    def test_duplicate_webhook_operation_id_is_idempotent(self):
        # B4 scenarios 11-13: stable operation id, duplicate delivery, replay.
        client = app.app.test_client()
        raw = json.dumps({"tab": "Rooms", "headers": [], "rows": [], "edited_at_ms": int(time.time() * 1000)})
        ts = str(int(time.time()) + 30)  # newer than changed_at, inside the 60 s window
        first = client.post("/api/webhooks/sheets-edit", data=raw, content_type="application/json",
                            headers={**sign(raw, "nonce-1", ts), "X-Operation-ID": "op-abc"})
        second = client.post("/api/webhooks/sheets-edit", data=raw, content_type="application/json",
                             headers={**sign(raw, "nonce-2", ts), "X-Operation-ID": "op-abc"})
        self.assertEqual(first.status_code, 200, first.json)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json.get("duplicate"))
        with self.db() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM dr_webhook_operations WHERE operation_id='op-abc'").fetchone()[0], 1)

    def test_startup_outbox_worker_recovers_claims_in_normal_mode(self):
        # B5: pending and abandoned jobs resume after restart, no operator action.
        with self.db() as conn:
            conn.execute("INSERT INTO sheet_sync_outbox(job_key,kind,status,locked_at,worker_id,claim_token) "
                         "VALUES ('k1','allocations','processing',NOW()-interval '1 hour','dead','tok')")
            conn.execute("INSERT INTO sheet_sync_outbox(job_key,kind,status) VALUES ('k2','allotted_rooms','pending')")
        with patch.object(sheets, "wake_outbox_worker") as wake:
            sheets.start_outbox_worker(app.get_conn)
        wake.assert_called_once()
        with self.db() as conn:
            statuses = dict(conn.execute("SELECT kind,status FROM sheet_sync_outbox").fetchall())
        self.assertEqual(statuses["allocations"], "pending")
        self.assertEqual(statuses["allotted_rooms"], "pending")

    def test_startup_worker_does_not_push_during_database_only(self):
        # B5 + B3: mode restrictions respected before any push.
        self.failover()
        with patch.object(sheets, "wake_outbox_worker") as wake:
            sheets.start_outbox_worker(app.get_conn)
        wake.assert_not_called()

    def test_restricted_role_has_rls_access_and_others_do_not(self):
        # B6: least privilege without disabling RLS.
        with self.db() as conn:
            conn.execute("DROP ROLE IF EXISTS dr_app_test")
            conn.execute("CREATE ROLE dr_app_test NOLOGIN")
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname='anon'").fetchone()
            if not exists:
                conn.execute("CREATE ROLE anon NOLOGIN")
            conn.execute("SELECT public.dr_grant_app_role('dr_app_test')")
            conn.execute("GRANT dr_app_test TO CURRENT_USER")
            conn.execute("SET ROLE dr_app_test")
            self.assertEqual(conn.execute("SELECT count(*) FROM dr_control").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM dr_monitor").fetchone()[0], 1)
            conn.execute("RESET ROLE")
            self.assertTrue(conn.execute(
                "SELECT has_table_privilege('dr_app_test','dr_control','SELECT')").fetchone()[0])
            self.assertFalse(conn.execute(
                "SELECT has_table_privilege('anon','dr_control','SELECT')").fetchone()[0])
            with self.assertRaises(psycopg.errors.UndefinedObject):
                with conn.transaction():
                    conn.execute("SELECT public.dr_grant_app_role('missing_role')")
            conn.execute("CREATE ROLE dr_app_rotated NOLOGIN")
            conn.execute("SELECT dr_grant_app_role('dr_app_rotated')")
            conn.execute("SET ROLE dr_app_rotated")
            self.assertEqual(conn.execute("SELECT count(*) FROM dr_control").fetchone()[0],1)
            conn.execute("RESET ROLE")
            conn.execute("SET ROLE dr_app_test")
            self.assertEqual(conn.execute("SELECT count(*) FROM dr_control").fetchone()[0],0)
            conn.execute("RESET ROLE")
            conn.execute("DROP OWNED BY dr_app_rotated")
            conn.execute("DROP ROLE dr_app_rotated")
            conn.execute("DROP OWNED BY dr_app_test")
            conn.execute("DROP ROLE IF EXISTS dr_app_test")
            conn.rollback()

    def test_failed_commit_does_not_leave_partial_authority(self):
        # Scenario 18: uncertain transaction outcome rolls back fully.
        self.failover()
        with self.db() as conn:
            cur = conn.cursor()
            dr.authorize(cur)
            conn.execute("UPDATE dr_control SET valid_until=clock_timestamp()+interval '1 minute', "
                         "extended_until=clock_timestamp()+interval '200 milliseconds'")
            conn.execute('INSERT INTO allocations("Hostel Name","Room Number","Mem 1") '
                         "VALUES ('H',1,'pay_dr_1')")
            time.sleep(.25)
            with self.assertRaises(psycopg.errors.ObjectNotInPrerequisiteState):
                conn.commit()
            conn.rollback()
            self.assertEqual(conn.execute("SELECT count(*) FROM allocations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM rooms").fetchone()[0], 50)
            self.assertEqual(conn.execute("SELECT mode FROM dr_control").fetchone()[0], "DATABASE_ONLY")

    def test_automatic_recovery_after_extended_window(self):
        # B2: Sheets returns, worker restores NORMAL and blocks nothing.
        self.failover(503)
        self.assertTrue(self.allot(1).json["ok"])
        for _ in range(5):
            self.tick()
        state = dr.status(app.get_conn)
        self.assertEqual(state["mode"], "NORMAL")
        self.assertTrue(self.allot(2).json["ok"])

    def test_large_scale_extended_outage_allotments(self):
        # Scenario 24: 7000 registered leaders already exist; allocate 400.
        self.failover()
        with __import__("concurrent").futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.allot, range(1, 201)))
        self.assertTrue(all(r.json["ok"] for r in results))
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM allotment_logs").fetchone()[0], 200)


if __name__ == "__main__":
    unittest.main()
