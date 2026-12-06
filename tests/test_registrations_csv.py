"""Registration CSV validation and upload behavior."""

import io
import os
import unittest

from registrations_csv import CsvImportError, MAX_CSV_BYTES, parse_registration_csv


HEADER = "Payment ID,Name,Email,Total Males,Total Females,QR Generated,Merged Into\n"


class CsvParserTests(unittest.TestCase):
    def test_valid_bookings_and_system_columns(self):
        data = (HEADER +
                "pay_demo_1,Aanya,aanya@example.com,0,1,Yes,pay_other\n" +
                "pay_demo_2,Kabir,kabir@example.com,2,1,No,\n").encode()
        rows = parse_registration_csv(data)
        self.assertEqual([(r["males"], r["females"]) for r in rows], [(0, 1), (2, 1)])
        self.assertNotIn("qr_generated", rows[0])
        self.assertNotIn("merged_into", rows[0])

    def test_rejects_duplicate_and_invalid_counts_before_import(self):
        data = (HEADER +
                "pay_demo_1,Aanya,aanya@example.com,1,0,,\n" +
                "pay_demo_1,Kabir,kabir@example.com,-1,0,,\n").encode()
        with self.assertRaises(CsvImportError) as caught:
            parse_registration_csv(data)
        self.assertTrue(any("duplicate Payment ID" in error for error in caught.exception.errors))
        self.assertTrue(any("Total Males" in error for error in caught.exception.errors))

    def test_rejects_oversized_file(self):
        with self.assertRaisesRegex(CsvImportError, "5 MB"):
            parse_registration_csv(b"x" * (MAX_CSV_BYTES + 1))


@unittest.skipUnless(os.environ.get("HOSPI_TEST_DATABASE_URL"), "Requires isolated HOSPI_TEST_DATABASE_URL")
class UploadIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as hospi
        import psycopg
        cls.hospi = hospi
        cls.db_url = os.environ["HOSPI_TEST_DATABASE_URL"]
        if not cls.db_url.endswith("dbname=hospi_pr_test"):
            raise RuntimeError("Integration tests require the hospi_pr_test database.")
        hospi.DATABASE_URL = cls.db_url
        hospi.DESK_PASSWORD = "csv-test-password"
        hospi.app.secret_key = "csv-test-secret"
        cls.psycopg = psycopg

    def setUp(self):
        with self.psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute('TRUNCATE public.allocations, public.registrations, public.rooms RESTART IDENTITY CASCADE')
                cur.execute("DELETE FROM public.app_settings WHERE key = 'registrations_source'")
        self.client = self.hospi.app.test_client()
        with self.client.session_transaction() as sess:
            sess.update(desk_auth=True, role="admin", username="admin")

    def _upload(self, content):
        return self.client.post(
            "/api/registrations/upload",
            data={"file": (io.BytesIO(content.encode()), "registrations.csv")},
            content_type="multipart/form-data",
        )

    def test_upload_lists_rows_and_preserves_system_state(self):
        response = self._upload(HEADER + "pay_demo_1,Aanya,aanya@example.com,1,1,Yes,\n")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["inserted"], 1)
        self.assertEqual(self.client.get("/api/registrations?q=Aanya").json["filtered"], 1)
        with self.psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT "QR Generated" FROM public.registrations WHERE "Payment ID" = %s', ("pay_demo_1",))
                self.assertEqual(cur.fetchone()[0], "No")
                cur.execute('UPDATE public.registrations SET "QR Generated" = %s WHERE "Payment ID" = %s', ("Yes", "pay_demo_1"))
        response = self._upload(HEADER + "pay_demo_1,Aanya Updated,aanya@example.com,1,1,No,\n")
        self.assertEqual(response.status_code, 200)
        with self.psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT "Name", "QR Generated" FROM public.registrations WHERE "Payment ID" = %s', ("pay_demo_1",))
                self.assertEqual(cur.fetchone(), ("Aanya Updated", "Yes"))
                cur.execute("SELECT value FROM public.app_settings WHERE key = 'registrations_source'")
                self.assertEqual(cur.fetchone()[0], "csv")

    def test_invalid_file_is_atomic(self):
        response = self._upload(HEADER +
                                "pay_demo_1,Aanya,aanya@example.com,1,0,,\n" +
                                "pay_demo_2,Kabir,kabir@example.com,-1,0,,\n")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get("/api/registrations").json["total_bookings"], 0)

    def test_operator_cannot_upload(self):
        with self.client.session_transaction() as sess:
            sess["role"] = "operator"
            sess["counter_id"] = 1
        response = self._upload(HEADER + "pay_demo_1,Aanya,aanya@example.com,1,0,,\n")
        self.assertEqual(response.status_code, 403)

    def test_allotted_booking_counts_cannot_change(self):
        first = self._upload(HEADER + "pay_demo_1,Aanya,aanya@example.com,0,2,,\n")
        self.assertEqual(first.status_code, 200)
        with self.psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'INSERT INTO public.rooms ("Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed") '
                    'VALUES (%s, %s, %s, %s, %s)',
                    ("Test Girls", 101, "Girls", 4, 4),
                )
                cur.execute(
                    'INSERT INTO public.allocations ("Hostel Name", "Room Number", "Mem 1") '
                    'VALUES (%s, %s, %s)', ("Test Girls", 101, "pay_demo_1"),
                )
        response = self._upload(HEADER + "pay_demo_1,Aanya Changed,aanya@example.com,1,1,,\n")
        self.assertEqual(response.status_code, 409)
        with self.psycopg.connect(self.db_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT "Name", "Total Males", "Total Females" FROM public.registrations '
                    'WHERE "Payment ID" = %s', ("pay_demo_1",),
                )
                self.assertEqual(cur.fetchone(), ("Aanya", 0, 2))


if __name__ == "__main__":
    unittest.main()
