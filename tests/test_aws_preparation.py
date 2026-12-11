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
                ALLOCATION_EMAIL_WORKER="standalone", WHATSAPP_WORKER="standalone", SHEETS_SERIALIZE_HTTP="1")


class AwsConfigurationTests(unittest.TestCase):
    def test_aws_configuration_requires_no_supabase_credentials(self):
        with patch.dict(os.environ, valid_env(), clear=True):
            validate_environment()

    def test_unsafe_profiles_fail_without_exposing_values(self):
        for overrides in ({"DISASTER_RECOVERY_ENABLED": "1"}, {"SECRET_KEY": ""},
                          {"DATABASE_URL": "postgresql://postgres:private@127.0.0.1/hospi"},
                          {"DATABASE_URL": "postgresql://user:private@remote.example/hospi"},
                          {"RECOVERY_DATABASE_URL": "postgresql://other:private@127.0.0.1/other"},
                          {"ALLOCATION_EMAIL_WORKER": "embedded"}):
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


if __name__ == "__main__":
    unittest.main()
