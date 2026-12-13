"""Regression tests for alphanumeric room numbers, manual transfers, and fresh Master Sheet discovery."""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import tests.test_hospitality_suite as ths  # noqa: E402
import app as app_mod  # noqa: E402
import room_ids  # noqa: E402
import sheets_sync  # noqa: E402


class AlphanumericRoomRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db_path = self.tmp.name
        ths.init_schema(self.db_path)
        app_mod.DATABASE_URL = self.db_path
        app_mod._logs_table_ensured = False
        app_mod._settings_table_ensured = False
        app_mod._sync_state_ensured = False
        app_mod._phase3_schema_ensured = False
        sheets_sync._outbox_table_ensured = False
        sheets_sync._last_rooms_pull_ts = 0.0
        sheets_sync._last_pull_ts = 0.0
        sheets_sync._pull_in_flight = False
        sheets_sync._invalidate_room_tabs_cache()
        app_mod._rl_buckets.clear()
        app_mod.ONLY_READY_ROOMS = True
        self._orig_is_conf = sheets_sync.is_configured
        sheets_sync.is_configured = lambda: False
        self.client = app_mod.app.test_client()
        sq = sqlite3.connect(self.db_path)
        sq.executescript("""
            DROP TABLE IF EXISTS Allocations;
            DROP TABLE IF EXISTS Rooms;
            CREATE TABLE Rooms (
                "Hostel Name" TEXT NOT NULL,
                "Room Number" TEXT NOT NULL,
                "Hostel Type" TEXT NOT NULL,
                "Capacity" INTEGER NOT NULL,
                "Bed" INTEGER NOT NULL,
                "Lock Put" INTEGER NOT NULL DEFAULT 0,
                "Password" TEXT,
                "Cleaning" INTEGER NOT NULL DEFAULT 0,
                "edit_frozen" INTEGER NOT NULL DEFAULT 0,
                "sheet_updated_at" TEXT,
                "config_version" INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY ("Hostel Name", "Room Number")
            );
            CREATE TABLE Allocations (
                "Hostel Name" TEXT NOT NULL,
                "Room Number" TEXT NOT NULL,
                "Mem 1" TEXT, "Mem 2" TEXT, "Mem 3" TEXT, "Mem 4" TEXT, "Mem 5" TEXT,
                PRIMARY KEY ("Hostel Name", "Room Number")
            );
            CREATE TABLE IF NOT EXISTS dr_requests (
                endpoint TEXT NOT NULL,
                request_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                payment_id TEXT,
                response_json TEXT,
                PRIMARY KEY (endpoint, request_id)
            );
        """)
        sq.commit()
        sq.close()
        with self.client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["desk_auth"] = True
            sess["admin_auth"] = True
            sess["role"] = "admin"
            sess["username"] = "admin_test"
            sess["user"] = "admin_test"

    def tearDown(self):
        sheets_sync.is_configured = self._orig_is_conf
        sheets_sync._outbox_wakeup.set()
        deadline = time.time() + 2.5
        while (sheets_sync._outbox_worker_running or sheets_sync._pull_in_flight) and time.time() < deadline:
            sheets_sync._outbox_wakeup.set()
            time.sleep(0.02)
        try:
            os.remove(self.db_path)
        except OSError:
            pass

    def test_manual_room_transfer_numeric_and_alphanumeric(self):
        conn = app_mod.get_conn()
        cur = conn.cursor()
        cur.execute(
            'INSERT INTO Registrations ("Payment ID","Name","Email","Team Name","Phone","Total Males","Total Females","Status") '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',
            ("pay_tr1", "Alice", "alice.transfer@example.com", "TeamT", "9999999991", 2, 0, "confirmed"),
        )
        for hostel, rno, pwd in [("Hostel 16A", "101", "1111"), ("Hostel 14", "A001", "0007"), ("Hostel 14", "A010", "0042")]:
            cur.execute(
                'INSERT INTO Rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning") '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',
                (hostel, rno, "Boys", 2, 2, 1, pwd, 1),
            )
        cur.execute(
            "INSERT INTO public.app_settings (key, value) VALUES ('fill_order', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (json.dumps({"Boys": ["Hostel 16A", "Hostel 14"], "Girls": []}),),
        )
        conn.commit()
        conn.close()

        with patch.object(sheets_sync, "validate_rooms_from_sheet", return_value={"ok": True, "synced": False}), \
             patch.object(sheets_sync, "push_allocations_updates"), \
             patch.object(sheets_sync, "push_allotted_rooms"), \
             patch.object(sheets_sync, "push_registration_updates"):
            # Initial allotment lands in numeric Hostel 16A / 101
            r_scan = self.client.post("/api/scan", json={"email": "alice.transfer@example.com", "request_id": "req_tr_1"})
            self.assertEqual(r_scan.status_code, 200, r_scan.get_json())
            self.assertEqual(r_scan.get_json()["rooms"][0]["room"], "101")

            # Manual transfer from numeric 101 -> alphanumeric A001
            r_to_alpha = self.client.post(
                "/api/allotments/alice.transfer@example.com/rooms",
                json={"assignments": [{"hostel": "Hostel 14", "room": "A001", "beds": 2}], "note": "move to A001"},
            )
            self.assertEqual(r_to_alpha.status_code, 200, r_to_alpha.get_json())
            d_alpha = r_to_alpha.get_json()
            self.assertTrue(d_alpha["ok"])
            self.assertEqual(len(d_alpha["rooms"]), 1)
            self.assertEqual(d_alpha["rooms"][0]["hostel"], "Hostel 14")
            self.assertEqual(d_alpha["rooms"][0]["room"], "A001")
            self.assertEqual(d_alpha["rooms"][0]["password"], "0007")

            # Manual transfer from alphanumeric A001 -> numeric 101 + alphanumeric A010 split
            r_to_mixed = self.client.post(
                "/api/allotments/alice.transfer@example.com/rooms",
                json={
                    "assignments": [
                        {"hostel": "Hostel 16A", "room": "101", "beds": 1},
                        {"hostel": "Hostel 14", "room": "A010", "beds": 1},
                    ],
                    "note": "split numeric + alpha",
                },
            )
            self.assertEqual(r_to_mixed.status_code, 200, r_to_mixed.get_json())
            d_mixed = r_to_mixed.get_json()
            self.assertTrue(d_mixed["ok"])
            self.assertEqual(
                [(r["hostel"], r["room"], r["mine"]) for r in d_mixed["rooms"]],
                [("Hostel 14", "A010", 1), ("Hostel 16A", "101", 1)],
            )

    def test_fresh_import_discovers_alphanumeric_hostels_and_prunes_dummy_hostels(self):
        conn = app_mod.get_conn()
        cur = conn.cursor()
        cur.execute(
            'INSERT INTO Registrations ("Payment ID","Name","Email","Team Name","Phone","Total Males","Total Females","Status") '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',
            ("pay_keep", "KeepUser", "keep@example.com", "TeamK", "9999999999", 1, 0, "confirmed"),
        )
        # Obsolete unallocated/unfrozen dummy hostel -> should be removed + pruned from fill_order
        cur.execute(
            'INSERT INTO Rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning","edit_frozen") '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            ("Dummy Hostel", "999", "Boys", 2, 2, 1, "9999", 1, 0),
        )
        # Obsolete allocated room -> must be preserved
        cur.execute(
            'INSERT INTO Rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning","edit_frozen") '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            ("Occupied Legacy", "101", "Boys", 2, 2, 1, "1111", 1, 0),
        )
        cur.execute(
            'INSERT INTO Allocations ("Hostel Name","Room Number","Mem 1") VALUES (%s,%s,%s)',
            ("Occupied Legacy", "101", "pay_keep"),
        )
        # Obsolete frozen room -> must be preserved
        cur.execute(
            'INSERT INTO Rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning","edit_frozen") '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            ("Frozen Legacy", "202", "Girls", 2, 2, 1, "2222", 1, 1),
        )
        cur.execute(
            "INSERT INTO public.app_settings (key, value) VALUES ('fill_order', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (json.dumps({"Boys": ["Dummy Hostel", "Occupied Legacy"], "Girls": ["Dummy Girls", "Frozen Legacy"]}),),
        )
        conn.commit()
        conn.close()

        ss = ths.FakeSpreadsheet({
            "Hostel 14": ths.FakeWorksheet("Hostel 14", [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Cleaning", "Password"],
                ["Hostel 14", "A001", "Boys", "2", "2", "Yes", "Yes", "0007"],
                ["Hostel 14", "A008", "Boys", "2", "2", "Yes", "Yes", "0088"],
                ["Hostel 14", "A010", "Boys", "2", "2", "Yes", "Yes", "0042"],
            ]),
            "Hostel 10": ths.FakeWorksheet("Hostel 10", [
                ["Password", "Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Cleaning"],
                ["0536", "Hostel 10", "B101", "Girls", "2", "2", "Yes", "Yes"],
            ]),
            "Hostel 16A": ths.FakeWorksheet("Hostel 16A", [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Cleaning", "Password"],
                ["Hostel 16A", "001", "Boys", "2", "2", "Yes", "Yes", "0111"],
                ["Hostel 16A", "101", "Boys", "2", "2", "Yes", "Yes", "1111"],
            ]),
        })

        with patch.dict(os.environ, {"ROOM_SHEET_TABS": ""}), \
             patch.object(sheets_sync, "_get_spreadsheet", return_value=ss), \
             patch.object(sheets_sync, "is_configured", return_value=True):
            res = sheets_sync.discover_new_hostels_from_sheet(app_mod.get_conn, force=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual(sorted(res["discovered"]), ["Hostel 10", "Hostel 14", "Hostel 16A"])

        conn = app_mod.get_conn()
        cur = conn.cursor()
        cur.execute('SELECT "Hostel Name", "Room Number", "Password" FROM Rooms')
        rooms_in_db = sorted(cur.fetchall(), key=lambda r: room_ids.room_pair_key((r[0], r[1])))
        cur.execute("SELECT value FROM public.app_settings WHERE key = 'fill_order'")
        fill_order = json.loads(cur.fetchone()[0])
        cur.execute('SELECT "Payment ID" FROM Registrations WHERE "Payment ID" = %s', ("pay_keep",))
        reg = cur.fetchone()
        cur.execute('SELECT "Mem 1" FROM Allocations WHERE "Hostel Name" = %s AND "Room Number" = %s', ("Occupied Legacy", "101"))
        alloc = cur.fetchone()
        conn.close()

        # Registrations and valid occupied/frozen rooms preserved; Dummy Hostel removed
        self.assertIsNotNone(reg)
        self.assertEqual(alloc[0], "pay_keep")
        room_keys = [(h, r) for h, r, _ in rooms_in_db]
        self.assertNotIn(("Dummy Hostel", "999"), room_keys)
        self.assertIn(("Occupied Legacy", "101"), room_keys)
        self.assertIn(("Frozen Legacy", "202"), room_keys)
        self.assertIn(("Hostel 14", "A001"), room_keys)
        self.assertIn(("Hostel 14", "A008"), room_keys)
        self.assertIn(("Hostel 14", "A010"), room_keys)
        self.assertIn(("Hostel 10", "B101"), room_keys)
        self.assertIn(("Hostel 16A", "001"), room_keys)
        self.assertIn(("Hostel 16A", "101"), room_keys)

        # Fill order pruned Dummy Hostel / Dummy Girls and appended discovered hostels
        self.assertNotIn("Dummy Hostel", fill_order["Boys"])
        self.assertNotIn("Dummy Girls", fill_order["Girls"])
        self.assertIn("Hostel 14", fill_order["Boys"])
        self.assertIn("Hostel 16A", fill_order["Boys"])
        self.assertIn("Hostel 10", fill_order["Girls"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
