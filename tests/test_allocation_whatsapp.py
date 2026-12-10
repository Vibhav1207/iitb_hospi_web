"""WhatsApp allotment notification tests: validation, error classification, isolation, and 7,000-queue check."""

import io
import json
import os
import unittest
import urllib.error
from unittest.mock import patch

import allocation_emails
import allocation_whatsapp
import sheets_sync


BOOKING = {
    "payment_id": "pay_wa_test",
    "name": "Aanya Rao",
    "team": "Team Nova",
    "email": "aanya@example.com",
    "phone": "9876543210",
    "males": 2,
    "females": 1,
}
ROOMS = [
    {"hostel": "Hostel 16A", "room": 101, "mine": 2, "password": "pwd_101"},
    {"hostel": "Hostel 16C", "room": 202, "mine": 1, "password": "pwd_202"},
]


def _wa_env(**extra):
    env = {
        "WHATSAPP_ENABLED": "true",
        "WHATSAPP_PROVIDER": "meta",
        "WHATSAPP_ACCESS_TOKEN": "test_wa_token",
        "WHATSAPP_PHONE_NUMBER_ID": "1234567890",
        "WHATSAPP_TEMPLATE_NAME": "hospi_allotment",
        "WHATSAPP_MAX_PER_SECOND": "1000000",
    }
    env.update(extra)
    return env


class _FakeCur:
    def __init__(self, state):
        self.s = state
        self.res = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def execute(self, q, p=None):
        ql = " ".join(q.split()).lower()
        self.res = []
        if "from public.app_settings where key = 'allocation_whatsapp_paused_until'" in ql:
            val = self.s["settings"].get("allocation_whatsapp_paused_until")
            self.res = [(float(val) - 1000.0,)] if val is not None else []
        elif "insert into public.app_settings (key, value)" in ql and "allocation_whatsapp_paused_until" in ql:
            self.s["settings"]["allocation_whatsapp_paused_until"] = str(1000.0 + float(p[0]))
        elif "from public.allocation_whatsapp_outbox" in ql and "for update skip locked" in ql:
            for jid, row in self.s["outbox"].items():
                if row["status"] == "pending":
                    self.res = [(jid, row["event_key"], row["recipient"], row["payload_json"], row["attempts"], row["payment_id"])]
                    return
        elif "insert into public.app_settings as gate" in ql:
            self.res = [("allocation_whatsapp_next_send",)]
        elif "update public.allocation_whatsapp_outbox" in ql and "set status = 'sending'" in ql:
            jid = p[0]
            self.s["outbox"][jid]["status"] = "sending"
            self.s["outbox"][jid]["attempts"] += 1
        elif "select 1 from public.allocation_whatsapp_outbox q" in ql:
            ek, pid, att = p
            if ek in self.s.get("superseded_keys", set()):
                self.res = []
                return
            for row in self.s["outbox"].values():
                if row["event_key"] == ek and row["payment_id"] == pid and row["status"] == "sending" and row["attempts"] == att:
                    self.res = [(1,)]
                    return
        elif "update public.allocation_whatsapp_outbox" in ql:
            status, error, msg_id, _, delay, jid, att = p
            row = self.s["outbox"][jid]
            row["status"] = status
            row["last_error"] = error
            if msg_id:
                row["provider_message_id"] = msg_id
            row["delay"] = delay

    def fetchone(self):
        return self.res[0] if self.res else None

    def fetchall(self):
        return self.res


class _FakeConn:
    def __init__(self, state):
        self.s = state

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def cursor(self):
        return _FakeCur(self.s)


class WhatsAppUnitTests(unittest.TestCase):
    def test_disabled_by_default_until_configured(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(allocation_whatsapp.configured())
            self.assertFalse(allocation_whatsapp.eligible(BOOKING))

    def test_phone_normalization_and_ambiguity_rejection(self):
        self.assertEqual(allocation_whatsapp.normalize_phone("9876543210"), "+919876543210")
        self.assertEqual(allocation_whatsapp.normalize_phone("09876543210"), "+919876543210")
        self.assertEqual(allocation_whatsapp.normalize_phone("919876543210"), "+919876543210")
        self.assertEqual(allocation_whatsapp.normalize_phone("+91 98765-43210"), "+919876543210")
        self.assertEqual(allocation_whatsapp.normalize_phone("+14155552671"), "+14155552671")
        self.assertEqual(allocation_whatsapp.normalize_phone("00447911123456"), "+447911123456")
        # Ambiguous or invalid numbers must return None (never guess country code)
        self.assertIsNone(allocation_whatsapp.normalize_phone("1234567890"))
        self.assertIsNone(allocation_whatsapp.normalize_phone("98765"))
        self.assertIsNone(allocation_whatsapp.normalize_phone("invalid-phone"))
        self.assertIsNone(allocation_whatsapp.normalize_phone(""))
        self.assertIsNone(allocation_whatsapp.normalize_phone(None))

    def test_payload_content_and_password_flag(self):
        with patch.dict(os.environ, _wa_env(), clear=True):
            tpl, payload = allocation_whatsapp.build_payload(BOOKING, ROOMS)
            self.assertEqual(tpl, "hospi_allotment")
            joined = " ".join(payload["parameters"])
            self.assertIn("Aanya Rao", joined)
            self.assertIn("Team Nova", joined)
            self.assertIn("pay_wa_test", joined)
            self.assertIn("2 boys, 1 girls", joined)
            self.assertIn("Hostel 16A: Room 101 (2 beds)", joined)
            self.assertIn("Hostel 16C: Room 202 (1 bed)", joined)
            self.assertNotIn("pwd_101", joined)
            self.assertNotIn("pwd_202", joined)

        with patch.dict(os.environ, _wa_env(WHATSAPP_INCLUDE_PASSWORDS="true"), clear=True):
            _, payload_pwd = allocation_whatsapp.build_payload(BOOKING, ROOMS)
            joined_pwd = " ".join(payload_pwd["parameters"])
            self.assertIn("pwd_101", joined_pwd)
            self.assertIn("pwd_202", joined_pwd)

    def test_error_classification_permanent_temp_pause_and_superseded(self):
        def make_http_err(code, meta_code):
            body = json.dumps({"error": {"code": meta_code, "message": "err"}}).encode("utf-8")
            return urllib.error.HTTPError("https://graph.facebook.com", code, "Err", {}, io.BytesIO(body))

        with patch.dict(os.environ, _wa_env(), clear=True):
            _, p = allocation_whatsapp.build_payload(BOOKING, ROOMS)
            pjson = json.dumps(p)

            # 1. Permanent recipient error (131026) -> immediate 'failed', no retry
            st_perm = {"settings": {}, "outbox": {1: {"event_key": "whatsapp:1", "recipient": "+919876543210", "payload_json": pjson, "attempts": 0, "payment_id": "p1", "status": "pending"}}}
            with patch("urllib.request.urlopen", side_effect=make_http_err(400, 131026)):
                self.assertTrue(allocation_whatsapp.send_pending_once(lambda: _FakeConn(st_perm)))
            self.assertEqual(st_perm["outbox"][1]["status"], "failed")

            # 2. Temporary rate limit (429 / 130429) -> stays 'pending' with retry delay
            st_tmp = {"settings": {}, "outbox": {1: {"event_key": "whatsapp:1", "recipient": "+919876543210", "payload_json": pjson, "attempts": 0, "payment_id": "p1", "status": "pending"}}}
            with patch("urllib.request.urlopen", side_effect=make_http_err(429, 130429)):
                self.assertTrue(allocation_whatsapp.send_pending_once(lambda: _FakeConn(st_tmp)))
            self.assertEqual(st_tmp["outbox"][1]["status"], "pending")
            self.assertGreater(st_tmp["outbox"][1]["delay"], 0)

            # 3. Auth/template error (401 / 190) -> pauses globally and blocks next claim
            st_cfg = {"settings": {}, "outbox": {
                1: {"event_key": "whatsapp:1", "recipient": "+919876543210", "payload_json": pjson, "attempts": 0, "payment_id": "p1", "status": "pending"},
                2: {"event_key": "whatsapp:2", "recipient": "+919876543211", "payload_json": pjson, "attempts": 0, "payment_id": "p2", "status": "pending"},
            }}
            with patch("urllib.request.urlopen", side_effect=make_http_err(401, 190)):
                self.assertTrue(allocation_whatsapp.send_pending_once(lambda: _FakeConn(st_cfg)))
            self.assertIn("allocation_whatsapp_paused_until", st_cfg["settings"])
            self.assertFalse(allocation_whatsapp.send_pending_once(lambda: _FakeConn(st_cfg)))

            # 4. Superseded (reset/transfer before send) -> marked failed='superseded', API not called
            st_sup = {"settings": {}, "superseded_keys": {"whatsapp:1"}, "outbox": {1: {"event_key": "whatsapp:1", "recipient": "+919876543210", "payload_json": pjson, "attempts": 0, "payment_id": "p1", "status": "pending"}}}
            with patch("urllib.request.urlopen", side_effect=AssertionError("Should not call API when superseded")):
                self.assertTrue(allocation_whatsapp.send_pending_once(lambda: _FakeConn(st_sup)))
            self.assertEqual(st_sup["outbox"][1]["status"], "failed")
            self.assertEqual(st_sup["outbox"][1]["last_error"], "superseded")

    def test_7000_queued_notifications_zero_sheets_calls(self):
        with patch.dict(os.environ, _wa_env(), clear=True):
            _, p = allocation_whatsapp.build_payload(BOOKING, ROOMS)
            pjson = json.dumps(p)
            state = {
                "settings": {},
                "outbox": {
                    i: {
                        "event_key": f"whatsapp:{i}",
                        "recipient": "+919876543210",
                        "payload_json": pjson,
                        "attempts": 0,
                        "payment_id": f"pay_{i}",
                        "status": "pending",
                    }
                    for i in range(1, 7001)
                },
            }

            class _FakeResp:
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    pass
                def read(self):
                    return b'{"messages":[{"id":"wamid.test"}]}'

            def boom(*a, **kw):
                raise AssertionError("Google Sheets API must never be called by WhatsApp pipeline")

            with patch.object(sheets_sync, "_get_spreadsheet", side_effect=boom), \
                 patch("urllib.request.urlopen", return_value=_FakeResp()):
                processed = 0
                while allocation_whatsapp.send_pending_once(lambda: _FakeConn(state)):
                    processed += 1
            self.assertEqual(processed, 7000)
            self.assertEqual(sum(1 for r in state["outbox"].values() if r["status"] == "sent"), 7000)

    def test_enqueue_isolation_never_breaks_allotment(self):
        with patch.dict(os.environ, _wa_env(), clear=True):
            class _BoomCur:
                connection = type("C", (), {"transaction": lambda self: self, "__enter__": lambda s: s, "__exit__": lambda s, *a: False})()
                def execute(self, *a, **kw):
                    raise RuntimeError("Outbox lock/table error")
                def fetchone(self):
                    return ("250ms", "50ms")
            # Must not raise even if both enqueue and marker fail
            allocation_whatsapp.enqueue_safely(_BoomCur(), BOOKING, ROOMS, 999)

    def test_independent_worker_modes(self):
        with patch.dict(os.environ, _wa_env(WHATSAPP_WORKER="standalone", DATABASE_URL="postgresql://x"), clear=True), \
             patch("threading.Thread") as mock_thread:
            allocation_whatsapp.start_embedded_worker()
            mock_thread.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
