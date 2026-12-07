"""Allocation email contents, idempotency, and delivery retry tests."""

import os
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

    def test_smtp_submission_uses_tls_and_the_lead_address(self):
        calls = []

        class FakeSMTP:
            def __init__(self, host, port, timeout):
                calls.append(("connect", host, port, timeout))

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def starttls(self):
                calls.append(("starttls",))

            def login(self, username, password):
                calls.append(("login", username, password))

            def send_message(self, message):
                calls.append(("send", message["To"], message["Subject"]))

        with patch.dict(os.environ, {
            "SMTP_HOST": "smtp.example.test", "SMTP_PORT": "587",
            "SMTP_USERNAME": "mailer", "SMTP_PASSWORD": "test-key",
            "ALLOCATION_EMAIL_FROM": "hospi@example.test",
        }), patch.object(allocation_emails.smtplib, "SMTP", FakeSMTP):
            allocation_emails._send("aanya@example.com", "Room assigned", "Room 101", "allocation:1")
        self.assertEqual(calls[0], ("connect", "smtp.example.test", 587, 15))
        self.assertEqual(calls[1], ("starttls",))
        self.assertEqual(calls[2], ("login", "mailer", "test-key"))
        self.assertEqual(calls[3], ("send", "aanya@example.com", "Room assigned"))


@unittest.skipUnless(os.environ.get("HOSPI_TEST_DATABASE_URL"), "Requires isolated HOSPI_TEST_DATABASE_URL")
class OutboxIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.psycopg = psycopg
        cls.db_url = os.environ["HOSPI_TEST_DATABASE_URL"]
        if not cls.db_url.endswith("dbname=hospi_pr_test"):
            raise RuntimeError("Email tests require the hospi_pr_test database.")

    def setUp(self):
        self.env = patch.dict(os.environ, {
            "SMTP_HOST": "smtp.example.test",
            "ALLOCATION_EMAIL_FROM": "hospi@example.test",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        with self.psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute("TRUNCATE public.allocation_email_outbox RESTART IDENTITY")

    def _conn(self):
        return self.psycopg.connect(self.db_url)

    def _queue(self, history_id=1, booking=BOOKING):
        with self._conn() as conn:
            with conn.cursor() as cur:
                result = allocation_emails.enqueue(cur, booking, ROOMS, history_id)
            conn.commit()
        return result

    def test_enqueue_once_per_allotment_and_send(self):
        self.assertTrue(self._queue())
        self.assertTrue(self._queue())
        self.assertTrue(self._queue(history_id=2))
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM public.allocation_email_outbox")
                self.assertEqual(cur.fetchone()[0], 2)
        with patch.object(allocation_emails, "_send") as sender:
            self.assertTrue(allocation_emails.send_pending_once(self._conn))
            sender.assert_called_once()
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status, sent_at IS NOT NULL FROM public.allocation_email_outbox WHERE event_key = 'allocation:1'")
                self.assertEqual(cur.fetchone(), ("sent", True))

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
        with patch.object(allocation_emails, "wake_worker"), patch.object(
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
        with patch.object(allocation_emails, "wake_worker"), patch.object(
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


if __name__ == "__main__":
    unittest.main()
