"""Allocation email contents, idempotency, and delivery retry tests."""

import os
import ssl
import unittest
from unittest.mock import patch

import allocation_emails


BOOKING = {
    "payment_id": "pay_email_test", "name": "Aanya Rao", "team": "Team Nova",
    "email": "aanya@example.com", "males": 2, "females": 1,
}
ROOMS = [
    {"hostel": "Boys Hostel", "room": 101, "mine": 2, "password": "secret"},
    {"hostel": "Girls Hostel", "room": 202, "mine": 1, "password": "secret"},
]


class MessageTests(unittest.TestCase):
    def test_team_lead_receives_both_room_assignments_without_room_password(self):
        subject, body = allocation_emails._message(BOOKING, ROOMS)
        self.assertIn("Team Nova", subject)
        self.assertIn("Boys Hostel, room 101 (2 beds)", body)
        self.assertIn("Girls Hostel, room 202 (1 bed)", body)
        self.assertNotIn("secret", body)

    def test_implicit_tls_and_last_moment_guard(self):
        with patch.dict(os.environ, {
            "SMTP_ENABLED": "true", "SMTP_HOST": "email-smtp.example.test", "SMTP_PORT": "2465",
            "SMTP_SECURITY": "ssl", "SMTP_USERNAME": "test", "SMTP_PASSWORD": "test",
            "ALLOCATION_EMAIL_FROM": "sender@example.test",
        }), patch.object(allocation_emails.smtplib, "SMTP_SSL") as smtp:
            def changed():
                raise allocation_emails.Superseded()
            with self.assertRaises(allocation_emails.Superseded):
                allocation_emails._send("to@example.test", "Test", "Body", "allocation:1", changed)
            self.assertEqual(smtp.call_args.args, ("email-smtp.example.test", 2465))
            context = smtp.call_args.kwargs["context"]
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            client = smtp.return_value.__enter__.return_value
            client.login.assert_called_once_with("test", "test")
            client.send_message.assert_not_called()

    def test_smtp_submission_uses_tls_and_the_lead_address(self):
        calls = []

        class FakeSMTP:
            def __init__(self, host, port, timeout):
                calls.append(("connect", host, port, timeout))

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def starttls(self, *, context):
                assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
                calls.append(("starttls",))

            def login(self, username, password):
                calls.append(("login", username, password))

            def send_message(self, message):
                calls.append(("send", message["To"], message["Subject"]))

        with patch.dict(os.environ, {
            "SMTP_ENABLED": "true", "SMTP_HOST": "smtp.example.test", "SMTP_PORT": "587", "SMTP_SECURITY": "starttls",
            "SMTP_USERNAME": "mailer", "SMTP_PASSWORD": "test-key",
            "ALLOCATION_EMAIL_FROM": "hospi@example.test",
        }), patch.object(allocation_emails.smtplib, "SMTP", FakeSMTP):
            allocation_emails._send("aanya@example.com", "Room assigned", "Room 101", "allocation:1")
        self.assertEqual(calls[0], ("connect", "smtp.example.test", 587, 15))
        self.assertEqual(calls[1], ("starttls",))
        self.assertEqual(calls[2], ("login", "mailer", "test-key"))
        self.assertEqual(calls[3], ("send", "aanya@example.com", "Room assigned"))


class GmailSafetyTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "SMTP_ENABLED": "true", "SMTP_HOST": "smtp.gmail.com", "SMTP_PORT": "587",
            "SMTP_USERNAME": "sender@gmail.com", "SMTP_PASSWORD": "fake-app-password",
            "SMTP_FROM_EMAIL": "sender@gmail.com", "SMTP_FROM_NAME": "Techfest Hospitality",
            "LOAD_TEST_MODE": "false", "SMTP_TEST_MODE": "false",
            # Windows/OpenSSL needs its OS directory even in an isolated env.
            **{key: os.environ[key] for key in ("SystemRoot", "SYSTEMROOT", "WINDIR") if key in os.environ},
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_gmail_multipart_and_verified_starttls(self):
        with patch.object(allocation_emails.smtplib, "SMTP") as smtp:
            subject, body = allocation_emails._message(dict(BOOKING, name="<script>Aanya</script>"), ROOMS)
            allocation_emails._send(BOOKING["email"], subject, body, "allocation:1")
            smtp.assert_called_once_with("smtp.gmail.com", 587, timeout=15)
            client = smtp.return_value.__enter__.return_value
            client.starttls.assert_called_once()
            client.login.assert_called_once_with("sender@gmail.com", "fake-app-password")
            msg = client.send_message.call_args.args[0]
            self.assertEqual(msg.get_content_type(), "multipart/alternative")
            self.assertIn("Payment ID: pay_email_test", msg.get_body(preferencelist=("plain",)).get_content())
            markup = msg.get_body(preferencelist=("html",)).get_content()
            self.assertIn("&lt;script&gt;", markup)
            self.assertNotIn("<script>", markup)
            self.assertIn("viewport", markup)
            self.assertIn("Room access", body)
            self.assertIn("Hospitality contact", body)
            self.assertNotIn("secret", markup)

    def test_test_mode_redirects_without_leaking_original_header(self):
        with patch.dict(os.environ, {"SMTP_TEST_MODE": "true", "SMTP_TEST_INBOX": "qa@example.com"}), patch.object(allocation_emails.smtplib, "SMTP") as smtp:
            allocation_emails._send(BOOKING["email"], "Test", "Body", "allocation:1")
            msg = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
            self.assertEqual(msg["To"], "qa@example.com")
            self.assertNotIn(BOOKING["email"], str(msg))
            self.assertTrue(msg["Subject"].startswith("[TEST]"))

    def test_test_mode_requires_inbox_before_connect(self):
        with patch.dict(os.environ, {"SMTP_TEST_MODE": "true"}), patch.object(allocation_emails.smtplib, "SMTP") as smtp:
            with self.assertRaises(ValueError):
                allocation_emails._send(BOOKING["email"], "Test", "Body", "allocation:1")
            smtp.assert_not_called()

    def test_disabled_and_load_test_block_enqueue_worker_and_transport(self):
        for settings in ({"SMTP_ENABLED": "false"}, {"LOAD_TEST_MODE": "true"}):
            with patch.dict(os.environ, settings), patch.object(allocation_emails.smtplib, "SMTP") as smtp:
                self.assertFalse(allocation_emails.configured())
                self.assertFalse(allocation_emails.enqueue(None, BOOKING, ROOMS, 1))
                self.assertFalse(allocation_emails.send_pending_once(None))
                with self.assertRaises(RuntimeError):
                    allocation_emails._send(BOOKING["email"], "Test", "Body", "allocation:1")
                smtp.assert_not_called()

    def test_explicit_enablement_required(self):
        os.environ.pop("SMTP_ENABLED")
        self.assertFalse(allocation_emails.configured())


class QueueGuardTests(unittest.TestCase):
    def _claim(self, budget=0, active=None):
        from unittest.mock import MagicMock
        conn = MagicMock()
        get_conn = MagicMock()
        get_conn.return_value.__enter__.return_value = conn
        cur = conn.cursor.return_value.__enter__.return_value
        job = (1, "allocation:1", "qa@example.com", "Test", "Body", 0, "pay_test")
        cur.fetchone.side_effect = [job, ("gate",), active, (budget,)]
        with patch.dict(os.environ, {"SMTP_MAX_PER_SECOND": "1", "SMTP_MAX_PER_DAY": "400"}):
            result = allocation_emails._claim(get_conn)
        return result, cur

    def test_daily_budget_defers_without_incrementing_attempts(self):
        (job, wait), cur = self._claim(budget=400)
        self.assertIsNone(job)
        self.assertEqual(wait, 60)
        self.assertFalse(any("attempts=attempts+1" in call.args[0] for call in cur.execute.call_args_list))

    def test_active_lease_defers_competing_worker(self):
        (job, wait), cur = self._claim(active=(1,))
        self.assertIsNone(job)
        self.assertEqual(wait, 1)
        self.assertFalse(any("attempts=attempts+1" in call.args[0] for call in cur.execute.call_args_list))

    def test_claim_reserves_attempt_and_expires_exhausted_jobs(self):
        (job, wait), cur = self._claim()
        self.assertIsNotNone(job)
        self.assertEqual(wait, 0)
        self.assertIn("retry_exhausted", cur.execute.call_args_list[0].args[0])
        self.assertIn("attempts=attempts+1", cur.execute.call_args.args[0])


class AdminEmailTests(unittest.TestCase):
    def test_admin_test_is_queued_and_operators_are_denied(self):
        import app
        from unittest.mock import MagicMock
        conn = MagicMock()
        client = app.app.test_client()
        with patch.object(app, "get_auth_identity", return_value={"role": "operator"}), patch.object(app, "get_conn") as db:
            self.assertEqual(client.post("/api/admin/email/test", json={}).status_code, 403)
            db.assert_not_called()
        with patch.object(app, "get_auth_identity", return_value=None):
            self.assertEqual(client.post("/api/admin/email/test", json={}).status_code, 401)
        with patch.object(app, "get_auth_identity", return_value={"role": "admin"}), patch.object(allocation_emails, "configured", return_value=True), patch.object(app, "get_conn", return_value=conn), patch.object(allocation_emails, "_send") as smtp:
            self.assertEqual(client.post("/api/admin/email/test", json={}).status_code, 400)
            result = client.post("/api/admin/email/test", json={"recipient": "qa@example.com", "idempotency_key": "smtp-test-001"})
            self.assertEqual(result.status_code, 202)
            sql, params = conn.cursor.return_value.__enter__.return_value.execute.call_args.args
            self.assertIn("ON CONFLICT", sql)
            self.assertEqual(params[0], "test:smtp-test-001")
            conn.commit.assert_called_once()
            smtp.assert_not_called()


@unittest.skipUnless(os.environ.get("HOSPI_TEST_DATABASE_URL"), "Requires isolated HOSPI_TEST_DATABASE_URL")
class OutboxIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.psycopg = psycopg
        cls.db_url = os.environ["HOSPI_TEST_DATABASE_URL"]
        if not cls.db_url.endswith("dbname=hospi_pr_test"):
            raise RuntimeError("Email tests require the hospi_pr_test database.")

    @classmethod
    def tearDownClass(cls):
        import app
        if app._db_pool:
            app._db_pool.close()
            app._db_pool = None

    def setUp(self):
        self.env = patch.dict(os.environ, {
            "SMTP_ENABLED": "true", "SMTP_HOST": "smtp.example.test", "ALLOCATION_EMAIL_WORKER": "standalone",
            "SMTP_MAX_PER_SECOND": "10000", "SMTP_MAX_PER_DAY": "100000",
            "ALLOCATION_EMAIL_FROM": "hospi@example.test",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        with self.psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute("TRUNCATE public.allocation_email_outbox, public.allotment_history, "
                            "public.allotment_logs RESTART IDENTITY")
                cur.execute("DELETE FROM public.app_settings WHERE key='allocation_email_next_send' OR starts_with(key,'allocation_email_due:')")

    def _conn(self):
        return self.psycopg.connect(self.db_url)

    def _queue(self, history_id=1, booking=BOOKING):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO public.allotment_logs (payment_id) VALUES (%s) "
                            "ON CONFLICT DO NOTHING", (booking["payment_id"],))
                cur.execute("INSERT INTO public.allotment_history (id, payment_id, action) "
                            "VALUES (%s,%s,'update') ON CONFLICT DO NOTHING",
                            (history_id, booking["payment_id"]))
                result = allocation_emails.enqueue(cur, booking, ROOMS, history_id)
            conn.commit()
        return result

    def test_enqueue_once_per_allotment_and_send(self):
        self.assertTrue(self._queue())
        self.assertTrue(self._queue())

        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM public.allocation_email_outbox")
                self.assertEqual(cur.fetchone()[0], 1)
        with patch.object(allocation_emails, "_send") as sender:
            self.assertTrue(allocation_emails.send_pending_once(self._conn))
            sender.assert_called_once()
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status, sent_at IS NOT NULL FROM public.allocation_email_outbox WHERE event_key = 'allocation:1'")
                self.assertEqual(cur.fetchone(), ("sent", True))
        self.assertTrue(self._queue(history_id=2))

    def test_failed_smtp_attempt_is_retryable(self):
        self._queue()
        with patch.object(allocation_emails, "_send", side_effect=RuntimeError("temporary outage")):
            self.assertTrue(allocation_emails.send_pending_once(self._conn))
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status, attempts, next_attempt_at > NOW() FROM public.allocation_email_outbox")
                self.assertEqual(cur.fetchone(), ("pending", 1, True))

    def test_missing_lead_email_is_not_queued(self):
        self.assertFalse(self._queue(booking={**BOOKING, "email": ""}))
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM public.allocation_email_outbox")
                self.assertEqual(cur.fetchone()[0], 0)

    def _allot_client(self):
        import app as hospi
        hospi.DATABASE_URL = self.db_url
        hospi.DESK_PASSWORD = "email-test-password"
        hospi.app.secret_key = "email-test-secret"
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("TRUNCATE public.allocations, public.registrations, public.rooms RESTART IDENTITY CASCADE")
                cur.execute("DELETE FROM public.app_settings WHERE key = 'only_ready_rooms'")
                cur.execute(
                    'INSERT INTO public.registrations '
                    '("Payment ID", "Name", "Email", "Total Males", "Total Females") '
                    'VALUES (%s, %s, %s, %s, %s)',
                    ("pay_email_test", "Aanya Rao", "aanya@example.com", 2, 0),
                )
                cur.execute(
                    'INSERT INTO public.rooms '
                    '("Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Cleaning") '
                    'VALUES (%s, %s, %s, %s, %s, TRUE, TRUE)',
                    ("Boys Hostel", 101, "Boys", 4, 4),
                )
        client = hospi.app.test_client()
        with client.session_transaction() as sess:
            sess.update(desk_auth=True, role="admin", username="admin")
        return hospi, client

    def test_scan_commits_one_notice_for_a_new_allotment(self):
        hospi, client = self._allot_client()
        with patch.object(allocation_emails, "_send", side_effect=AssertionError), patch.object(
            hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}
        ):
            first = client.post("/api/scan", json={"payment_id": "pay_email_test"})
            self.assertEqual(first.status_code, 200, first.json)
            self.assertTrue(first.json["ok"])
            second = client.post("/api/scan", json={"payment_id": "pay_email_test"})
            self.assertFalse(second.json["ok"])
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT recipient, status, body FROM public.allocation_email_outbox")
                rows = cur.fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0:2], ("aanya@example.com", "pending"))
                self.assertIn("Boys Hostel, room 101", rows[0][2])

    def test_app_allot_queues_the_same_team_lead_notice(self):
        hospi, client = self._allot_client()
        with patch.object(allocation_emails, "_send", side_effect=AssertionError), patch.object(
            hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}
        ):
            response = client.post(
                "/api/app/allot", json={"leader": {"payment_id": "pay_email_test"}}
            )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["ok"])
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT recipient, status FROM public.allocation_email_outbox")
                self.assertEqual(cur.fetchall(), [("aanya@example.com", "pending")])


    def test_missing_table_and_insert_error_recover_once(self):
        hospi, client = self._allot_client()
        with self._conn() as c:
            c.execute("ALTER TABLE allocation_email_outbox RENAME TO email_hidden")
        try:
            with patch.object(hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}):
                result = client.post("/api/scan", json={"payment_id": BOOKING["payment_id"]})
                self.assertTrue(result.json["ok"], result.json)
                status = client.get("/api/registrations")
                self.assertEqual(status.json["registrations"][0]["email_notice"], "recovery")
        finally:
            with self._conn() as c:
                c.execute("ALTER TABLE email_hidden RENAME TO allocation_email_outbox")
        allocation_emails.recover(self._conn)
        allocation_emails.recover(self._conn)
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM allocation_email_outbox").fetchone(), (1,))
            self.assertEqual(c.execute("SELECT action FROM allotment_history").fetchone(), ("update",))
            c.execute("ALTER TABLE allocation_email_outbox ADD CONSTRAINT reject_email CHECK(false) NOT VALID")
        try:
            hospi, client = self._allot_client()
            with patch.object(hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}):
                result = client.post("/api/app/allot", json={"leader": {"payment_id": BOOKING["payment_id"]}})
                self.assertTrue(result.json["ok"], result.json)
            with self._conn() as c:
                self.assertEqual(c.execute("SELECT count(*) FROM allocations").fetchone(), (1,))
                self.assertEqual(c.execute("SELECT count(*) FROM app_settings WHERE starts_with(key,'allocation_email_due:')").fetchone(), (1,))
        finally:
            with self._conn() as c:
                c.execute("ALTER TABLE allocation_email_outbox DROP CONSTRAINT reject_email")
        allocation_emails.recover(self._conn)
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM allocation_email_outbox").fetchone(), (2,))

    def test_recovery_preserves_history_and_merged_group_snapshot(self):
        hospi, client = self._allot_client()
        with self._conn() as c:
            c.execute("""INSERT INTO registrations ("Payment ID","Name","Email","Total Males","Merged Into")
                         VALUES ('pay_member','Member','member@example.test',1,'pay_email_test')""")
            c.execute("""UPDATE registrations SET "Team Name"='Group One'
                         WHERE "Payment ID"='pay_email_test'""")
        with (patch.object(hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}),
              patch.object(allocation_emails, "enqueue", side_effect=RuntimeError())):
            self.assertTrue(client.post("/api/scan", json={"payment_id": BOOKING["payment_id"]}).json["ok"])
        with self._conn() as c:
            history = c.execute("SELECT * FROM allotment_history").fetchall()
            logs = c.execute("SELECT * FROM allotment_logs").fetchall()
            self.assertEqual(history[0][2], "update")
        with patch.object(hospi.sheets_sync, "_get_spreadsheet", side_effect=AssertionError) as sheet:
            allocation_emails.recover(self._conn)
            sheet.assert_not_called()
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT * FROM allotment_history").fetchall(), history)
            self.assertEqual(c.execute("SELECT * FROM allotment_logs").fetchall(), logs)
            recipient, body = c.execute("SELECT recipient,body FROM allocation_email_outbox").fetchone()
            self.assertEqual(recipient, BOOKING["email"])
            for expected in ("Booking: Group One", "3 boys", "room 101 (3 beds)"):
                self.assertIn(expected, body)

    def test_recovery_retires_stale_markers_without_editing_audit_rows(self):
        hospi, client = self._allot_client()
        with (patch.object(hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}),
              patch.object(allocation_emails, "enqueue", side_effect=RuntimeError())):
            for reset in (True, False):
                self.assertTrue(client.post("/api/scan", json={"payment_id": BOOKING["payment_id"]}).json["ok"])
                if reset:
                    self.assertTrue(client.post("/api/reset", json={}).json["ok"])
                else:
                    with self._conn() as c:
                        c.execute("""INSERT INTO allotment_history(payment_id,action,rooms_summary,note)
                                     VALUES ('pay_email_test','sheet_transfer','A -> B','Organizer edit')""")
                with self._conn() as c:
                    before = c.execute("SELECT * FROM allotment_history ORDER BY id").fetchall()
                # A superseded event must be retired before rebuilding its body.
                with patch.object(allocation_emails, "_recovery_snapshot", side_effect=AssertionError) as snapshot:
                    allocation_emails.recover(self._conn)
                    snapshot.assert_not_called()
                with self._conn() as c:
                    self.assertEqual(c.execute("SELECT * FROM allotment_history ORDER BY id").fetchall(), before)
                    self.assertEqual(c.execute("SELECT count(*) FROM allocation_email_outbox").fetchone(), (0,))
                    self.assertEqual(c.execute("SELECT count(*) FROM app_settings WHERE "
                                               "starts_with(key,'allocation_email_due:')").fetchone(), (0,))

    def test_dual_write_failure_still_commits_allotment(self):
        hospi, client = self._allot_client()
        with self._conn() as c:
            c.execute("""ALTER TABLE app_settings ADD CONSTRAINT test_no_markers
                         CHECK (NOT starts_with(key,'allocation_email_due:')) NOT VALID""")
        try:
            with (patch.object(hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}),
                  patch.object(allocation_emails, "enqueue", side_effect=RuntimeError()),
                  self.assertLogs(allocation_emails.log, level="CRITICAL") as logs):
                self.assertTrue(client.post("/api/scan", json={"payment_id": BOOKING["payment_id"]}).json["ok"])
            self.assertIn("intent unavailable", logs.output[0])
            with self._conn() as c:
                self.assertEqual(c.execute("SELECT count(*) FROM allocations").fetchone(), (1,))
        finally:
            with self._conn() as c:
                c.execute("ALTER TABLE app_settings DROP CONSTRAINT test_no_markers")

    def test_disabled_history_never_backfilled(self):
        hospi, client = self._allot_client()
        with patch.dict(os.environ, {"SMTP_HOST": ""}), patch.object(
                hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}):
            self.assertTrue(client.post("/api/scan", json={"payment_id": BOOKING["payment_id"]}).json["ok"])
        allocation_emails.recover(self._conn)
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM allocation_email_outbox").fetchone(), (0,))

    def test_reset_and_transfer_suppress_obsolete_notices(self):
        for reset in (False, True):
            hospi, client = self._allot_client()
            with patch.object(hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}):
                self.assertTrue(client.post("/api/scan", json={"payment_id": BOOKING["payment_id"]}).json["ok"])
                if reset:
                    result = client.post("/api/reset", json={})
                else:
                    with self._conn() as c:
                        c.execute("""INSERT INTO rooms ("Hostel Name","Room Number","Hostel Type",
                                  "Capacity","Bed","Lock Put","Cleaning")
                                  VALUES ('Boys Hostel',102,'Boys',4,4,true,true)""")
                    result = client.post("/api/allotments/pay_email_test/rooms", json={
                        "assignments": [{"hostel": "Boys Hostel", "room": 102, "beds": 2}]})
                self.assertTrue(result.json["ok"], result.json)
            with patch.object(allocation_emails, "_send") as smtp:
                self.assertTrue(allocation_emails.send_pending_once(self._conn))
                smtp.assert_not_called()
            with self._conn() as c:
                self.assertEqual(c.execute("SELECT last_error FROM allocation_email_outbox ORDER BY id DESC LIMIT 1").fetchone(), ("superseded",))

    def test_standalone_process_restart(self):
        import subprocess
        import sys
        import textwrap
        self._allot_client()
        web = textwrap.dedent("""
            import allocation_emails
            from unittest.mock import patch
            with patch.object(allocation_emails.threading.Thread, 'start') as start:
                import app
                start.assert_not_called()
            client = app.app.test_client()
            with client.session_transaction() as sess:
                sess.update(desk_auth=True, role="admin")
            with (patch.object(app.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}),
                  patch.object(allocation_emails, "enqueue", side_effect=RuntimeError()),
                  patch.object(allocation_emails, "_send") as send):
                assert client.post("/api/scan", json={"payment_id": "pay_email_test"}).json["ok"]
                send.assert_not_called()
            if app._db_pool:
                app._db_pool.close()
        """)
        # Run the real module entry point in two new interpreters. Both
        # transports are intercepted before the worker module is loaded.
        program = """
import runpy, smtplib, sys, time
from unittest.mock import patch
with patch.object(smtplib, 'SMTP') as smtp, patch.object(smtplib, 'SMTP_SSL') as implicit, \\
        patch.object(time, 'sleep', side_effect=SystemExit(0)):
    try:
        runpy.run_module('allocation_emails', run_name='__main__')
    except SystemExit:
        print(smtp.return_value.__enter__.return_value.send_message.call_count)
        assert not implicit.called
        assert not {"app", "gspread", "sheets_sync"}.intersection(sys.modules)
"""
        env = dict(os.environ, DATABASE_URL=self.db_url, SMTP_SECURITY="starttls",
                   SMTP_PORT="587", SMTP_USERNAME="mock", SMTP_PASSWORD="mock")
        for key in ("GOOGLE_SHEET_ID", "GOOGLE_SERVICE_ACCOUNT_JSON"):
            env.pop(key, None)
        subprocess.run([sys.executable, "-B", "-c", web], env=env, capture_output=True,
                       text=True, timeout=20, check=True)
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT action FROM allotment_history").fetchall(), [("update",)])
            self.assertEqual(c.execute("SELECT count(*) FROM allocation_email_outbox").fetchone(), (0,))
            c.execute("UPDATE allotment_logs SET email='wrong@example.test', leader_name='Wrong'")
        for expected in ("1", "0"):
            result = subprocess.run([sys.executable, "-B", "-c", program], env=env,
                                    capture_output=True, text=True, timeout=20, check=True)
            self.assertEqual(result.stdout.strip(), expected)
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT status, attempts, recipient FROM allocation_email_outbox").fetchone(),
                             ("sent", 1, BOOKING["email"]))
            self.assertEqual(c.execute("SELECT action FROM allotment_history").fetchall(), [("update",)])
            self.assertIn("Hello Aanya Rao", c.execute("SELECT body FROM allocation_email_outbox").fetchone()[0])

    def test_pending_restart_and_competing_workers(self):
        from concurrent.futures import ThreadPoolExecutor
        self._queue()
        # The producer connection is closed. Two fresh consumers race for one event.
        with ThreadPoolExecutor(2) as workers, patch.object(allocation_emails, "_send") as smtp:
            results = list(workers.map(lambda _: allocation_emails.send_pending_once(self._conn), range(2)))
            self.assertEqual(sorted(results), [False, True])
            smtp.assert_called_once()

    def test_worker_start_failure_and_locked_queue_do_not_fail_scan(self):
        hospi, client = self._allot_client()
        with patch.dict(os.environ, {"ALLOCATION_EMAIL_WORKER": "embedded", "DATABASE_URL": self.db_url}), \
                patch.object(allocation_emails.threading.Thread, "start", side_effect=RuntimeError()):
            allocation_emails.start_embedded_worker()
        with self._conn() as c, patch.object(hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}):
            c.execute("LOCK TABLE allocation_email_outbox IN ACCESS EXCLUSIVE MODE")
            result = client.post("/api/scan", json={"payment_id": BOOKING["payment_id"]})
            self.assertTrue(result.json["ok"], result.json)
            self.assertEqual(c.execute("SELECT action FROM allotment_history").fetchone(), ("update",))
        allocation_emails.recover(self._conn)
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM allocation_email_outbox").fetchone(), (1,))

    def test_worker_locks_are_independent_of_allotment(self):
        from contextlib import contextmanager
        self._queue()
        with self._conn() as desk, self._conn() as worker:
            desk.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
            worker.execute("SET LOCAL lock_timeout='500ms'")

            @contextmanager
            def held():
                yield worker  # Hold the outbox and rate row locks for inspection.

            job, _ = allocation_emails._claim(held)
            self.assertIsNotNone(job)
            self.assertEqual(worker.execute("SELECT count(*) FROM pg_locks WHERE "
                                            "pid=pg_backend_pid() AND locktype='advisory'").fetchone(), (0,))
            desk.commit()
            self.assertTrue(desk.execute("SELECT pg_try_advisory_xact_lock(hashtext('hospi_allot'))").fetchone()[0])
            worker.rollback()

    def test_restart_claim_fencing_and_rate(self):
        self._queue()
        with patch.dict(os.environ, {"SMTP_MAX_PER_SECOND": "0.1"}):
            job, _ = allocation_emails._claim(self._conn)
            self.assertIsNotNone(job)
            self.assertFalse(allocation_emails.send_pending_once(self._conn))
            with self._conn() as c:
                c.execute("UPDATE allocation_email_outbox SET locked_at=NOW()-interval '3 minutes'")
            self.assertIsNone(allocation_emails._claim(self._conn)[0])
            with self._conn() as c:
                c.execute("DELETE FROM app_settings WHERE key='allocation_email_next_send' OR starts_with(key,'allocation_email_due:')")
            new_job, _ = allocation_emails._claim(self._conn)
            with patch.object(allocation_emails, "_send") as smtp:
                allocation_emails._deliver(self._conn, job)
                smtp.assert_not_called()
                allocation_emails._deliver(self._conn, new_job)
                smtp.assert_called_once()

    def test_thirty_minute_outage_auth_throttling_and_retry_cap(self):
        import smtplib
        self._queue()
        # Advance the database due time instead of sleeping for 31m45s.
        failures = [ConnectionRefusedError(), smtplib.SMTPAuthenticationError(535, b"private"),
                    smtplib.SMTPDataError(454, b"private")] + [TimeoutError()] * 4
        elapsed = 0
        with patch.object(allocation_emails, "_send", side_effect=failures + [None]):
            for delay in [15, 30, 60, 120, 240, 480, 960]:
                self.assertTrue(allocation_emails.send_pending_once(self._conn))
                with self._conn() as c:
                    status, seconds, error = c.execute("""SELECT status, extract(epoch FROM
                        next_attempt_at-updated_at), last_error FROM allocation_email_outbox""").fetchone()
                    self.assertEqual((status, seconds), ("pending", delay))
                    self.assertNotIn("private", error)
                    c.execute("UPDATE allocation_email_outbox SET next_attempt_at=NOW()")
                elapsed += delay
            self.assertGreater(elapsed, 1800)
            self.assertTrue(allocation_emails.send_pending_once(self._conn))
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT status, attempts FROM allocation_email_outbox").fetchone(), ("sent", 8))
            c.execute("UPDATE allocation_email_outbox SET status='pending', attempts=7")
        with patch.object(allocation_emails, "_send", side_effect=TimeoutError()):
            self.assertTrue(allocation_emails.send_pending_once(self._conn))
            self.assertFalse(allocation_emails.send_pending_once(self._conn))
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT status FROM allocation_email_outbox").fetchone(), ("failed",))


    def test_7000_job_backlog(self):
        from psycopg_pool import ConnectionPool
        import time
        with self._conn() as c:
            c.execute("""INSERT INTO allotment_history(payment_id, action)
                         SELECT 'pay_load_'||n, 'update' FROM generate_series(1,7000) n""")
            c.execute("INSERT INTO allotment_logs(payment_id) SELECT payment_id FROM allotment_history")
            events = c.execute("SELECT id, payment_id FROM allotment_history").fetchall()
        started = time.monotonic()
        import sheets_sync
        # Guard both client acquisition and HTTP, including metadata calls.
        with (
            ConnectionPool(self.db_url, min_size=1, max_size=1) as pool,
            patch.object(sheets_sync, "_get_spreadsheet", side_effect=AssertionError) as sheet,
            patch("requests.sessions.Session.request", side_effect=AssertionError) as http,
            patch.dict(os.environ, {"SMTP_SECURITY": "starttls", "SMTP_PORT": "2587"}),
            patch.object(allocation_emails.smtplib, "SMTP") as smtp,
            patch.object(allocation_emails.smtplib, "SMTP_SSL", side_effect=AssertionError),
            patch.object(allocation_emails.ssl, "create_default_context", return_value=ssl.create_default_context()),
        ):
            with pool.connection() as c, c.cursor() as cur, c.pipeline():
                for event, pid in events:
                    allocation_emails.enqueue(cur, dict(BOOKING, payment_id=pid), ROOMS, event)
            allocation_emails.recover(pool.connection)
            for _ in range(7000):
                self.assertTrue(allocation_emails.send_pending_once(pool.connection))
            self.assertFalse(allocation_emails.send_pending_once(pool.connection))
            submissions = smtp.return_value.__enter__.return_value.send_message.call_args_list
            self.assertEqual(len(submissions), 7000)
            self.assertEqual(len({call.args[0]["Message-ID"] for call in submissions}), 7000)
            sheet.assert_not_called()
            http.assert_not_called()
        with self._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM allocation_email_outbox "
                                       "WHERE status='sent' AND attempts=1").fetchone(), (7000,))
        print(f"7000 mocked submissions in {time.monotonic()-started:.2f}s", flush=True)

    def test_three_counters_latency_and_sheets(self):
        from concurrent.futures import ThreadPoolExecutor
        import statistics
        import threading
        import time
        from psycopg_pool import ConnectionPool
        hospi, _ = self._allot_client()
        with self._conn() as c:
            c.execute("""INSERT INTO rooms ("Hostel Name","Room Number","Hostel Type",
                      "Capacity","Bed","Lock Put","Cleaning")
                      SELECT 'Boys Hostel',n,'Boys',4,4,true,true FROM generate_series(102,132) n""")
            c.execute("""INSERT INTO registrations ("Payment ID","Name","Email","Total Males")
                      SELECT 'pay_run_'||n,'Test','test@example.test',1 FROM generate_series(1,103) n""")
        clients = [hospi.app.test_client() for _ in range(3)]
        for counter, client in enumerate(clients, 1):
            with client.session_transaction() as sess:
                sess.update(desk_auth=True, role="operator", counter_id=counter)
        barrier = threading.Barrier(3)

        def scan(n):
            client = clients[n % 3]
            pid = f"pay_run_{n}"
            barrier.wait(timeout=5)
            start = time.perf_counter()
            if n % 2:
                result = client.post("/api/scan", json={"payment_id": pid})
            else:
                result = client.post("/api/app/allot", json={"leader": {"payment_id": pid}})
            ms = (time.perf_counter() - start) * 1000
            self.assertTrue(result.json["ok"], result.json)
            return ms

        with ThreadPoolExecutor(4) as executor, ConnectionPool(self.db_url, min_size=1, max_size=1) as pool, \
                patch.object(hospi.sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True}) as validate, \
                patch.object(hospi.sheets_sync, "_get_spreadsheet") as sheet, \
                patch.object(hospi.sheets_sync, "is_configured", return_value=False):
            list(executor.map(scan, [1, 2, 3]))  # Warm the web pool and create worker fixtures.
            for index, mode in enumerate(("disabled", "enabled", "unavailable", "slow")):
                started = threading.Event()
                def submit(*args):
                    started.set()
                    if mode == "slow":
                        time.sleep(15)
                    elif mode == "unavailable":
                        raise ConnectionRefusedError()

                validate.reset_mock()
                with patch.dict(os.environ, {"SMTP_HOST": "" if not index else "smtp.example.test"}), \
                        patch.object(allocation_emails, "_send", side_effect=submit):
                    if index:
                        # Keep one due job available regardless of the previous worker's speed.
                        fixture = clients[0].post("/api/scan", json={"payment_id": f"pay_run_{100+index}"})
                        self.assertTrue(fixture.json["ok"], fixture.json)
                        validate.reset_mock()

                    def process():
                        while not stop.is_set() and allocation_emails.send_pending_once(pool.connection):
                            pass
                    stop = threading.Event()
                    if index:
                        worker = executor.submit(process)
                        self.assertTrue(started.wait(5))
                    timings = []
                    for first in range(4 + index*24, 28 + index*24, 3):
                        timings.extend(executor.map(scan, range(first, first+3)))
                    stop.set()
                    if index:
                        if mode == "slow":
                            self.assertFalse(worker.done())
                        worker.result(timeout=20)
                    self.assertEqual(validate.call_count, 24)
                    sheet.assert_not_called()
                    print(f"{mode} n=24 median={statistics.median(timings):.1f}ms "
                          f"p95={sorted(timings)[22]:.1f}ms max={max(timings):.1f}ms", flush=True)


if __name__ == "__main__":
    unittest.main()
