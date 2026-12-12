"""AWS safeguards with no database, Sheets or notification transport."""
import importlib.util
import os
from pathlib import Path
import runpy
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import app
import sheets_sync
from deployment.aws.runtime import validate_environment

ROOT = Path(__file__).resolve().parents[1]


def valid_env():
    return dict(HOSPITALITY_DEPLOYMENT="aws", DISASTER_RECOVERY_ENABLED="0", SECRET_KEY="s" * 64,
                DESK_PASSWORD="test-confirmation", ADMIN_PASSWORD_HASH="test-hash",
                OPERATOR_1_PASSWORD_HASH="test-hash", OPERATOR_2_PASSWORD_HASH="test-hash",
                OPERATOR_3_PASSWORD_HASH="test-hash", DATABASE_URL="postgresql://hospi_app:test@127.0.0.1/hospi",
                ALLOCATION_EMAIL_WORKER_UNUSED="", EMAIL_WORKER="standalone", WHATSAPP_WORKER="standalone", SHEETS_SERIALIZE_HTTP="1")


class AwsConfigurationTests(unittest.TestCase):
    def test_aws_configuration_requires_no_supabase_credentials(self):
        with patch.dict(os.environ, valid_env(), clear=True):
            validate_environment()

    def test_unsafe_profiles_fail_without_exposing_values(self):
        for overrides in ({"DISASTER_RECOVERY_ENABLED": "1"}, {"SECRET_KEY": ""},
                          {"DATABASE_URL": "postgresql://postgres:private@127.0.0.1/hospi"},
                          {"DATABASE_URL": "postgresql://user:private@remote.example/hospi"},
                          {"RECOVERY_DATABASE_URL": "postgresql://other:private@127.0.0.1/other"},
                          {"EMAIL_WORKER": "embedded"}):
            with self.subTest(overrides=list(overrides)), patch.dict(os.environ, {**valid_env(), **overrides}, clear=True):
                with self.assertRaises(RuntimeError) as exc:
                    validate_environment()
                self.assertNotIn("private", str(exc.exception))

    def test_multiple_gunicorn_workers_rejected(self):
        with patch.dict(os.environ, {"GUNICORN_WORKERS": "2"}):
            with self.assertRaises(RuntimeError):
                runpy.run_path(str(ROOT / "deployment/aws/gunicorn/gunicorn.conf.py"))

    def test_gunicorn_thread_bounds_enforced(self):
        for bad in ("0", "9"):
            with patch.dict(os.environ, {"GUNICORN_WORKERS": "1", "GUNICORN_THREADS": bad}):
                with self.assertRaises(RuntimeError):
                    runpy.run_path(str(ROOT / "deployment/aws/gunicorn/gunicorn.conf.py"))

    def test_android_cors_and_dr_feature_flag(self):
        with patch.dict(os.environ, {"DISASTER_RECOVERY_ENABLED": "0"}):
            client = app.app.test_client()
            with client.session_transaction() as s:
                s.update(desk_auth=True, role="operator", username="op1")
            res = client.get("/api/frontend/bootstrap", headers={"Origin": "https://localhost"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers.get("Access-Control-Allow-Origin"), "https://localhost")
            self.assertIn("X-Request-ID", res.headers.get("Access-Control-Expose-Headers", ""))
            self.assertFalse(res.get_json()["features"]["disaster_recovery"])

    def test_disabled_dr_endpoints_and_ui_never_access_database(self):
        with patch.dict(os.environ, {"DISASTER_RECOVERY_ENABLED": "0"}), patch.object(app, "get_conn", side_effect=AssertionError("DB forbidden")):
            client = app.app.test_client()
            with client.session_transaction() as s:
                s.update(desk_auth=True, role="admin", username="admin")
            for method, path in (("GET", "/api/disaster-recovery"), ("POST", "/api/disaster-recovery"),
                                 ("POST", "/api/disaster-recovery/resolve"), ("POST", "/api/webhooks/recovery-monitor")):
                response = client.open(path, method=method, json={"confirm": True})
                self.assertIn(response.status_code, (403, 404))
            html = client.get("/desk").get_data(as_text=True)
            self.assertNotIn('id="drPanel"', html)
            self.assertIn("hospi.pendingAllocations.v2:", html)
            self.assertIn("/api/allocation-requests/", html)

    def test_wsgi_preserves_session_identity_and_resumes_outbox(self):
        env = {**valid_env(), "HOSPITALITY_DEPLOYMENT": "aws"}
        old_wsgi = app.app.wsgi_app
        old_config = {k: app.app.config[k] for k in ("SESSION_COOKIE_SECURE", "SESSION_COOKIE_HTTPONLY", "SESSION_COOKIE_SAMESITE")}
        try:
            with patch.dict(os.environ, env, clear=True), patch.object(sheets_sync, "wake_outbox_worker") as wake:
                result = runpy.run_path(str(ROOT / "wsgi.py"))
                self.assertIs(result["application"], app.app)
                wake.assert_called_once_with(app.get_conn)
                self.assertTrue(app.app.config["SESSION_COOKIE_SECURE"])
                self.assertTrue(app.app.config["SESSION_COOKIE_HTTPONLY"])
        finally:
            app.app.wsgi_app = old_wsgi
            app.app.config.update(old_config)

    def test_sheets_transport_is_serialized(self):
        active = 0
        peak = 0
        lock = threading.Lock()
        def request(*args, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(.005)
            with lock:
                active -= 1
        transport = SimpleNamespace(request=request)
        client = SimpleNamespace(http_client=transport, set_timeout=lambda timeout: None,
                                 open_by_key=lambda key: SimpleNamespace(id=key))
        with patch.dict(os.environ, {"GOOGLE_SHEET_ID": "isolated", "GOOGLE_SERVICE_ACCOUNT_JSON": "{}", "SHEETS_SERIALIZE_HTTP": "1"}), \
             patch.object(sheets_sync, "_cached_ss", None), \
             patch.object(sheets_sync.Credentials, "from_service_account_info"), \
             patch.object(sheets_sync.gspread, "authorize", return_value=client):
            sheets_sync._get_spreadsheet()
            with ThreadPoolExecutor(max_workers=15) as executor:
                list(executor.map(lambda _: transport.request(), range(15)))
        self.assertEqual(peak, 1)

    def test_legacy_sheet_sync_queue_absent_is_safe(self):
        executed = []
        rolled_back = []
        class FakeCursor:
            def execute(self, sql, params=None):
                executed.append(sql)
            def fetchone(self):
                return (None,)
        class FakeConn:
            def cursor(self):
                return FakeCursor()
            def rollback(self):
                rolled_back.append(True)
            def commit(self):
                raise AssertionError("Should not commit when legacy table is absent")
            def close(self):
                pass
        old_loaded = sheets_sync._retries_loaded
        try:
            sheets_sync._retries_loaded = False
            with patch.dict(os.environ, {"GOOGLE_SHEET_ID": "isolated", "GOOGLE_SERVICE_ACCOUNT_JSON": "{}"}):
                self.assertEqual(sheets_sync.load_persisted_retries(FakeConn), 0)
            sheets_sync._clear_persisted_retries(FakeConn)
            self.assertEqual(executed, ["SELECT to_regclass('public.sheet_sync_queue')"] * 2)
            self.assertEqual(len(rolled_back), 2)
        finally:
            sheets_sync._retries_loaded = old_loaded

    def test_grants_sql_guards_optional_dr_objects(self):
        sql = (ROOT / "deployment/aws/database/grants.sql").read_text(encoding="utf-8")
        self.assertIn("to_regclass('public.' || tbl)", sql)
        self.assertIn("to_regprocedure('public.dr_prepare_manual(text)')", sql)
        self.assertIn("to_regprocedure('public.dr_census()')", sql)

    def test_check_runtime_supports_16_table_source_schema(self):
        source_tables = {
            "public." + t for t in (
                "allocation_counter_intents", "allocation_email_outbox", "allocation_requests",
                "allocation_whatsapp_outbox", "allocations", "allotment_history", "allotment_logs",
                "app_settings", "counter_displays", "dr_requests", "registrations", "rooms",
                "sheet_sync_outbox", "sync_state", "sync_watermarks", "webhook_nonces",
            )
        }
        class FakeCur:
            def __init__(self):
                self._res = None
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def execute(self, sql, params=None):
                if "pg_roles" in sql:
                    self._res = (False, False)
                elif "to_regclass" in sql:
                    name = params[0] if params else "public.dr_control"
                    self._res = (name,) if name in source_tables else (None,)
                elif "has_table_privilege" in sql:
                    self._res = (params[0] in source_tables,)
            def fetchone(self):
                return self._res
        class FakeConn:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def cursor(self):
                return FakeCur()
        import psycopg
        with patch.dict(os.environ, {**valid_env(), "BULK_ALLOT_ENABLED": "false"}, clear=True), \
             patch.object(psycopg, "connect", return_value=FakeConn()):
            runpy.run_path(str(ROOT / "deployment/aws/scripts/check-runtime.py"))
        with patch.dict(os.environ, {**valid_env(), "BULK_ALLOT_ENABLED": "true"}, clear=True), \
             patch.object(psycopg, "connect", return_value=FakeConn()):
            with self.assertRaises(RuntimeError) as exc:
                runpy.run_path(str(ROOT / "deployment/aws/scripts/check-runtime.py"))
            self.assertIn("bulk_allot_jobs", str(exc.exception))


class EmailQrLookupAndScanTests(unittest.TestCase):
    """Isolated SQLite-backed tests for email QR scanning, duplicate rejection, counter display, and Payment ID fallback."""

    def _make_db(self):
        import sqlite3
        raw = sqlite3.connect(":memory:")
        raw.executescript("""
            CREATE TABLE Registrations (
                "Payment ID" TEXT PRIMARY KEY,
                "Name" TEXT,
                "Team Name" TEXT,
                "Email" TEXT,
                "Total Males" INTEGER,
                "Total Females" INTEGER,
                "Merged Into" TEXT,
                "Phone" TEXT
            );
            CREATE TABLE Rooms (
                "Hostel Name" TEXT,
                "Room Number" TEXT,
                "Hostel Type" TEXT,
                "Capacity" INTEGER,
                "Bed" INTEGER,
                "Cleaning" BOOLEAN,
                "Lock Put" BOOLEAN,
                "Password" TEXT,
                edit_frozen BOOLEAN DEFAULT 0,
                PRIMARY KEY ("Hostel Name", "Room Number")
            );
            CREATE TABLE Allocations (
                "Hostel Name" TEXT,
                "Room Number" TEXT,
                "Mem 1" TEXT,
                "Mem 2" TEXT,
                "Mem 3" TEXT,
                "Mem 4" TEXT,
                "Mem 5" TEXT,
                PRIMARY KEY ("Hostel Name", "Room Number")
            );
            CREATE TABLE allotment_logs (
                payment_id TEXT PRIMARY KEY,
                group_name TEXT,
                leader_name TEXT,
                email TEXT,
                total_males INTEGER,
                total_females INTEGER,
                merged_members TEXT,
                rooms_summary TEXT,
                note TEXT,
                updated_at TEXT
            );
            CREATE TABLE allotment_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_id TEXT,
                action TEXT,
                rooms_summary TEXT,
                note TEXT,
                created_at TEXT
            );
            CREATE TABLE counter_displays (
                counter_id INTEGER PRIMARY KEY,
                state TEXT NOT NULL DEFAULT 'WAITING',
                payment_id TEXT,
                payload_json TEXT,
                version INTEGER DEFAULT 1,
                updated_at TEXT
            );
            CREATE TABLE allocation_counter_intents (
                counter_id INTEGER PRIMARY KEY,
                request_id TEXT,
                revision INTEGER DEFAULT 0,
                published_version INTEGER DEFAULT 0
            );
            CREATE TABLE allocation_requests (
                request_id TEXT PRIMARY KEY,
                owner TEXT,
                endpoint TEXT,
                fingerprint TEXT,
                state TEXT,
                generation INTEGER DEFAULT 1,
                payment_id TEXT,
                counter_id INTEGER,
                failure TEXT,
                result TEXT,
                updated_at TEXT
            );
            CREATE TABLE dr_requests (
                endpoint TEXT,
                request_id TEXT,
                fingerprint TEXT,
                payment_id TEXT,
                status_code INTEGER,
                response_json TEXT,
                created_at TEXT,
                updated_at TEXT,
                PRIMARY KEY (endpoint, request_id)
            );
            CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE sync_state (key TEXT PRIMARY KEY, version INTEGER DEFAULT 0, updated_at TEXT);
            INSERT INTO sync_state VALUES ('allotments', 1, CURRENT_TIMESTAMP);
            INSERT INTO counter_displays (counter_id, state, version) VALUES (1, 'WAITING', 1);
            INSERT INTO Registrations VALUES ('pay_alice', 'Alice', 'Team A', 'Alice@Example.COM', 1, 0, NULL, '');
            INSERT INTO Registrations VALUES ('pay_bob', 'Bob', 'Team B', 'bob@example.com', 1, 0, NULL, '');
            INSERT INTO Registrations VALUES ('pay_dup1', 'Dup 1', 'Team D', 'dup@example.com', 1, 0, NULL, '');
            INSERT INTO Registrations VALUES ('pay_dup2', 'Dup 2', 'Team D', '  DUP@example.com ', 1, 0, NULL, '');
            INSERT INTO Registrations VALUES ('pay_pref', 'Pay Email', 'Team P', 'pay_user@example.com', 1, 0, NULL, '');
            INSERT INTO Rooms VALUES ('Hostel 11C', '101', 'Boys', 3, 3, 1, 1, '0482', 0);
        """)

        class CompatCursor:
            def __init__(self, c):
                self._c = c
                self._last = None
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def execute(self, sql, params=()):
                s = sql.replace("public.", "").replace("::jsonb", "")
                if "to_regclass('public.allocation_requests')" in sql:
                    self._last = [("allocation_requests", "allocation_counter_intents")]
                    return self
                if "pg_try_advisory_lock" in s or "pg_advisory_unlock" in s or "pg_advisory_xact_lock" in s or "SET LOCAL" in s or "SET statement_timeout" in s:
                    self._last = [(1,)]
                    return self
                if "NOW()" in s:
                    s = s.replace("NOW()", "CURRENT_TIMESTAMP")
                s = s.replace(" FOR UPDATE", "")
                if "ANY(%s)" in s:
                    s = s.replace("= ANY(%s)", "IN ANY(%s)")
                    idx = 0
                    new_params = []
                    parts = s.split("ANY(%s)")
                    out_sql = [parts[0]]
                    for part in parts[1:]:
                        seq = list(params[idx])
                        idx += 1
                        if not seq:
                            out_sql.append("(NULL)")
                        else:
                            out_sql.append("(" + ",".join("?" for _ in seq) + ")")
                            new_params.extend(seq)
                        out_sql.append(part)
                    while idx < len(params):
                        new_params.append(params[idx])
                        idx += 1
                    s = "".join(out_sql)
                    params = tuple(new_params)
                else:
                    s = s.replace("%s", "?")
                if "ON CONFLICT(counter_id) DO UPDATE" in s:
                    s = s.replace("INSERT INTO allocation_counter_intents", "INSERT OR REPLACE INTO allocation_counter_intents").split("ON CONFLICT")[0]
                    s = s.replace(")", ", revision, published_version)")
                    # Simpler: handle allocation_counter_intents upsert directly
                    self._c.execute("INSERT OR REPLACE INTO allocation_counter_intents (counter_id, request_id, revision, published_version) VALUES (?, ?, COALESCE((SELECT revision FROM allocation_counter_intents WHERE counter_id=?), 0) + 1, NULL)", (params[0], params[1], params[0]))
                    self._last = None
                    return self
                if "ON CONFLICT (payment_id) DO UPDATE" in s:
                    s = s.replace("INSERT INTO allotment_logs", "INSERT OR REPLACE INTO allotment_logs").split("ON CONFLICT")[0]
                if "ON CONFLICT (key) DO UPDATE" in s:
                    s = s.replace("INSERT INTO sync_state", "INSERT OR REPLACE INTO sync_state").split("ON CONFLICT")[0]
                if "ON CONFLICT DO NOTHING RETURNING payment_id" in s:
                    s = s.replace("INSERT INTO dr_requests", "INSERT OR IGNORE INTO dr_requests").split("ON CONFLICT")[0]
                    self._c.execute(s, params)
                    self._last = [(params[3],)] if self._c.rowcount else []
                    return self
                if "RETURNING version" in s:
                    s = s.replace("RETURNING version", "")
                    s = s.replace("version=counter_displays.version+1", "version=COALESCE(version,0)+1")
                    self._c.execute(s, params)
                    self._c.execute("SELECT version FROM counter_displays WHERE counter_id=?", (params[0],))
                    self._last = [self._c.fetchone()]
                    return self
                if "RETURNING id" in s:
                    s = s.replace("RETURNING id", "")
                    self._c.execute(s, params)
                    self._last = [(self._c.lastrowid,)]
                    return self
                self._c.execute(s, params)
                self._last = None
                return self
            def fetchone(self):
                if self._last is not None:
                    return self._last[0] if self._last else None
                row = self._c.fetchone()
                if row and any(isinstance(v, str) and v.startswith('{"ok":') for v in row):
                    import json as _json
                    return tuple(_json.loads(v) if isinstance(v, str) and v.startswith('{"ok":') else v for v in row)
                return row
            def fetchmany(self, n):
                return self._c.fetchmany(n)
            def fetchall(self):
                return self._c.fetchall()
            @property
            def rowcount(self):
                return self._c.rowcount

        class CompatConn:
            def __init__(self, r):
                self._r = r
                self.autocommit = False
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def transaction(self):
                return self
            def cursor(self):
                return CompatCursor(self._r.cursor())
            @property
            def rowcount(self):
                return self._r.total_changes
            def commit(self):
                self._r.commit()
            def rollback(self):
                self._r.rollback()
            def close(self):
                pass

        return raw, CompatConn(raw)

    def test_email_qr_scan_duplicate_rejection_and_payment_id_fallback(self):
        import allocation_recovery
        raw, conn = self._make_db()
        try:
            # 0. Recovery canonical fingerprint matches regardless of email case/whitespace.
            fp1, _ = allocation_recovery.canonical("scan", {"payment_id": "  Alice@Example.COM  "}, app.normalize_pid)
            fp2, _ = allocation_recovery.canonical("scan", {"payment_id": "alice@example.com"}, app.normalize_pid)
            self.assertEqual(fp1, fp2)

            with patch.dict(os.environ, {"DISASTER_RECOVERY_ENABLED": "0", "EMAIL_ENABLED": "false"}), \
                 patch.object(app, "get_conn", return_value=conn), \
                 patch.object(app.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}), \
                 patch.object(app.sheets_sync, "is_configured", return_value=False):
                client = app.app.test_client()
                with client.session_transaction() as s:
                    s.update(desk_auth=True, role="operator", counter_id=1, username="op1")

                # 1. Duplicate email must fail with 409 and allocate 0 rooms.
                res_dup = client.post("/api/scan", json={"payment_id": "  dup@example.com  "})
                self.assertEqual(res_dup.status_code, 409)
                self.assertFalse(res_dup.get_json()["ok"])
                self.assertIn("Multiple registrations", res_dup.get_json()["error"])
                self.assertEqual(raw.execute("SELECT count(*) FROM Allocations").fetchone()[0], 0)

                # 2. Email QR scan resolves to pay_alice, allots, and updates counter 1 display.
                res_email = client.post("/api/scan", json={"payment_id": "  alice@example.com  "})
                self.assertEqual(res_email.status_code, 200)
                body_email = res_email.get_json()
                self.assertTrue(body_email["ok"])
                self.assertEqual(body_email["booking"]["payment_id"], "pay_alice")
                self.assertEqual(body_email["rooms"][0]["hostel"], "Hostel 11C")
                self.assertEqual(body_email["live_counter_id"], 1)

                # 3. Already-allotted email QR returns already=True without double-allotting.
                res_already = client.post("/api/scan", json={"payment_id": "ALICE@example.com"})
                self.assertEqual(res_already.status_code, 200)
                self.assertTrue(res_already.get_json()["already"])

                # 4. Android /api/app/lookup supports email in both email and payment_id fields, and rejects duplicates.
                res_lookup = client.post("/api/app/lookup", json={"payment_id": "  BOB@EXAMPLE.COM "})
                self.assertEqual(res_lookup.status_code, 200)
                self.assertEqual(res_lookup.get_json()["booking"]["payment_id"], "pay_bob")
                self.assertEqual(client.post("/api/app/lookup", json={"email": "dup@example.com"}).status_code, 409)

                # 5. Backward compatibility: Payment ID QR still works.
                res_pid = client.post("/api/scan", json={"payment_id": "pay_bob"})
                self.assertEqual(res_pid.status_code, 200)
                self.assertTrue(res_pid.get_json()["ok"])
                self.assertEqual(res_pid.get_json()["booking"]["payment_id"], "pay_bob")

                # 6. Counter display API reflects latest allotted booking.
                res_live = client.get("/api/live/1/state")
                self.assertEqual(res_live.status_code, 200)
                self.assertEqual(res_live.get_json()["allotment"]["leader_name"], "Bob")

                # 7. Recovery & updated scanner UI placeholders remain intact.
                html = client.get("/desk").get_data(as_text=True)
                self.assertIn("name@example.com or pay_live_0001", html)
                self.assertIn("hospi.pendingAllocations.v2:", html)
                self.assertIn("/api/allocation-requests/", html)
        finally:
            raw.close()

    def test_coordinated_recovery_with_email_and_pay_prefix_email(self):
        import json, uuid
        import allocation_recovery
        raw, conn = self._make_db()
        try:
            # 1. Emails containing "pay_" must not be truncated as Payment IDs.
            self.assertEqual(app.normalize_pid("  pay_user@Example.COM  "), "pay_user@example.com")
            self.assertEqual(app.normalize_pid("https://techfest.org/pass?id=pay_live_0001"), "pay_live_0001")

            req_id = str(uuid.uuid4())
            dup_req_id = str(uuid.uuid4())
            with patch.dict(os.environ, {"DISASTER_RECOVERY_ENABLED": "0", "EMAIL_ENABLED": "false"}), \
                 patch.object(app, "get_conn", return_value=conn), \
                 patch.object(app.psycopg, "connect", return_value=conn), \
                 patch.object(app.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}), \
                 patch.object(app.sheets_sync, "is_configured", return_value=False):
                client = app.app.test_client()
                with client.session_transaction() as s:
                    s.update(desk_auth=True, role="operator", counter_id=1, username="op1")

                # 2. Duplicate email rejected BEFORE creating allocation_requests row or allocating rooms.
                res_dup = client.post("/api/scan", headers={"X-Request-ID": dup_req_id}, json={"payment_id": "dup@example.com"})
                self.assertEqual(res_dup.status_code, 409)
                self.assertEqual(raw.execute("SELECT count(*) FROM allocation_requests WHERE request_id=?", (dup_req_id,)).fetchone()[0], 0)
                self.assertEqual(raw.execute("SELECT count(*) FROM Allocations").fetchone()[0], 0)

                # 3. Coordinated scan with pay_user@example.com resolves to pay_pref BEFORE recovery fingerprinting.
                res = client.post("/api/scan", headers={"X-Request-ID": req_id}, json={"payment_id": "  pay_user@Example.COM  "})
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.get_json()["booking"]["payment_id"], "pay_pref")

                row = raw.execute("SELECT state, payment_id, fingerprint FROM allocation_requests WHERE request_id=?", (req_id,)).fetchone()
                self.assertEqual(row[0], "COMMITTED")
                self.assertEqual(row[1], "pay_pref")
                expected_fp, _ = allocation_recovery.canonical("scan", {"payment_id": "pay_pref"}, app.normalize_pid)
                self.assertEqual(row[2], expected_fp)

                # 4. Safe retry with the same X-Request-ID using Payment ID replays the COMMITTED receipt.
                res_replay = client.post("/api/scan", headers={"X-Request-ID": req_id}, json={"payment_id": "pay_pref"})
                self.assertEqual(res_replay.status_code, 200)
                replay_body = res_replay.get_json()
                self.assertTrue(replay_body["ok"])
                self.assertTrue(replay_body["recovered"])
                self.assertEqual(replay_body["booking"]["payment_id"], "pay_pref")

                # 5. Reusing X-Request-ID for a different booking conflicts (409).
                res_conflict = client.post("/api/scan", headers={"X-Request-ID": req_id}, json={"payment_id": "bob@example.com"})
                self.assertEqual(res_conflict.status_code, 409)

                # 6. Parking with email matches the resolved pay_pref fingerprint cleanly.
                res_park = client.post(f"/api/allocation-requests/{req_id}/park", json={"payment_id": "pay_user@example.com"})
                self.assertEqual(res_park.status_code, 200)
                self.assertTrue(res_park.get_json()["ok"])
        finally:
            raw.close()


if __name__ == "__main__":
    unittest.main()
