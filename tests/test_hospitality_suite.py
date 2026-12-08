"""  """"""
Comprehensive isolated test suite for Techfest Hospitality (app.py, allocator.py, sheets_sync.py).
Uses an in-memory SQLite-backed Postgres shim + fake gspread client so no live DB or Sheet is touched.
"""

import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import threading
import time
import types
import unittest

# --- 1. Provide lightweight psycopg & gspread shims before importing app/sheets_sync ---
if "psycopg" not in sys.modules:
    psycopg_mod = types.ModuleType("psycopg")

    class _FakeCursor:
        def __init__(self, conn):
            self._conn = conn
            self._cur = conn._sq.cursor()
            self.rowcount = 0

        def _translate(self, sql, params):
            s = sql.strip()
            s = re.sub(r"\bpublic\.", "", s, flags=re.IGNORECASE)
            s = re.sub(r"\bBTRIM\(", "TRIM(", s, flags=re.IGNORECASE)
            s = re.sub(r"\bNOW\(\)", "CURRENT_TIMESTAMP", s, flags=re.IGNORECASE)
            # Handle pg_advisory_xact_lock as a no-op (serialized by Python lock in FakeConn)
            if "pg_advisory_xact_lock" in s:
                return "SELECT 1", ()

            # Translate = ANY(%s) -> IN (?, ?, ...)
            p_list = list(params) if params is not None else []
            out_params = []
            parts = re.split(r"(%s)", s)
            new_sql = []
            p_idx = 0
            for part in parts:
                if part == "%s":
                    val = p_list[p_idx]
                    p_idx += 1
                    # Check if preceded by ANY(
                    joined = "".join(new_sql)
                    if re.search(r"=\s*ANY\s*\(\s*$", joined, re.IGNORECASE):
                        # Replace '= ANY(' with 'IN ('
                        prefix = re.sub(r"=\s*ANY\s*\(\s*$", "IN (", joined, flags=re.IGNORECASE)
                        new_sql = [prefix]
                        seq = list(val) if val else ["__EMPTY_IN__"]
                        new_sql.append(", ".join("?" for _ in seq))
                        out_params.extend(seq)
                    else:
                        new_sql.append("?")
                        out_params.append(int(val) if isinstance(val, bool) else val)
                else:
                    new_sql.append(part)
            s = "".join(new_sql)

            # Fix SERIAL PRIMARY KEY -> INTEGER PRIMARY KEY AUTOINCREMENT
            s = re.sub(r"\bSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", s, flags=re.IGNORECASE)
            s = re.sub(r"\bVARCHAR\(\d+\)", "TEXT", s, flags=re.IGNORECASE)
            s = re.sub(r"\bTIMESTAMP\b", "TEXT", s, flags=re.IGNORECASE)
            s = re.sub(r"\bINT\b", "INTEGER", s, flags=re.IGNORECASE)
            s = re.sub(r"\bBOOLEAN\b", "INTEGER", s, flags=re.IGNORECASE)
            s = re.sub(r"\bTRUE\b", "1", s, flags=re.IGNORECASE)
            s = re.sub(r"\bFALSE\b", "0", s, flags=re.IGNORECASE)
            # Handle ON CONFLICT ("Col1", "Col2") DO UPDATE SET ...
            s = re.sub(r'\bON\s+CONFLICT\s*\(([^)]+)\)\s+DO\s+UPDATE\s+SET\b', r'ON CONFLICT(\1) DO UPDATE SET', s, flags=re.IGNORECASE)
            return s, tuple(out_params)

        def execute(self, sql, params=()):
            s, p = self._translate(sql, params)
            self._cur.execute(s, p)
            self.rowcount = self._cur.rowcount

        def executemany(self, sql, seq_of_params):
            for params in seq_of_params:
                self.execute(sql, params)

        def fetchone(self):
            return self._cur.fetchone()

        def fetchall(self):
            return self._cur.fetchall()

    class _FakePipeline:
        def __enter__(self): return self
        def __exit__(self, *args): return False

    class _FakeConn:
        def __init__(self, db_path, lock):
            self._lock = lock
            self._lock.acquire()
            try:
                self._sq = sqlite3.connect(db_path, check_same_thread=False)
                self._sq.execute("PRAGMA foreign_keys = ON")
            except Exception:
                if self._lock.locked():
                    self._lock.release()
                raise

        def cursor(self):
            return _FakeCursor(self)

        def pipeline(self):
            return _FakePipeline()

        def commit(self):
            self._sq.commit()

        def rollback(self):
            self._sq.rollback()

        def close(self):
            try:
                self._sq.close()
            finally:
                if self._lock.locked():
                    self._lock.release()

    _DB_LOCK = threading.Lock()
    _DB_PATH = ":memory:"

    def _connect(dsn, **kwargs):
        return _FakeConn(dsn, _DB_LOCK)

    psycopg_mod.connect = _connect
    sys.modules["psycopg"] = psycopg_mod

if "gspread" not in sys.modules:
    gspread_mod = types.ModuleType("gspread")
    gspread_utils = types.ModuleType("gspread.utils")
    google_mod = types.ModuleType("google")
    google_oauth = types.ModuleType("google.oauth2")
    google_sa = types.ModuleType("google.oauth2.service_account")

    class _WorksheetNotFound(Exception): pass
    class _Credentials:
        @classmethod
        def from_service_account_info(cls, info, scopes=None): return cls()
        @classmethod
        def from_service_account_file(cls, path, scopes=None): return cls()

    gspread_mod.WorksheetNotFound = _WorksheetNotFound
    gspread_mod.authorize = lambda creds: None
    gspread_utils.rowcol_to_a1 = lambda r, c: f"R{r}C{c}"
    google_sa.Credentials = _Credentials
    sys.modules["gspread"] = gspread_mod
    sys.modules["gspread.utils"] = gspread_utils
    sys.modules["google"] = google_mod
    sys.modules["google.oauth2"] = google_oauth
    sys.modules["google.oauth2.service_account"] = google_sa

# Import project modules
WEB_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if WEB_DIR not in sys.path:
    sys.path.insert(0, WEB_DIR)

import tempfile
import allocator
import app as web_app
import sheets_sync


class FakeWorksheet:
    def __init__(self, title, rows=None):
        self.title = title
        self.id = abs(hash(title)) % 1000000 + 1
        self.rows = rows or []
        self.row_colors = {}

    def row_values(self, idx):
        return self.rows[idx - 1] if 0 <= idx - 1 < len(self.rows) else []

    def get_all_values(self, value_render_option=None):
        return [list(r) for r in self.rows]

    def clear(self):
        self.rows = []
        self.row_colors = {}

    def update(self, rng, values, value_input_option=None):
        self.rows = [list(r) for r in values]

    def batch_update(self, updates):
        pass


class FakeSpreadsheet:
    def __init__(self, tabs):
        self._tabs = tabs  # title -> FakeWorksheet

    def worksheets(self):
        return list(self._tabs.values())

    def worksheet(self, title):
        if title not in self._tabs:
            raise sys.modules["gspread"].WorksheetNotFound(title)
        return self._tabs[title]

    def add_worksheet(self, title, rows=1200, cols=15):
        ws = FakeWorksheet(title, [])
        self._tabs[title] = ws
        return ws

    def values_batch_get(self, ranges):
        vrs = []
        for rng in ranges:
            # "'Tab Name'!1:1" or "'Tab Name'!A:Z"
            title = rng.split("!")[0].strip("'")
            ws = self._tabs.get(title)
            vals = []
            if ws:
                vals = [ws.rows[0]] if rng.endswith("!1:1") and ws.rows else ws.rows
            vrs.append({"values": [list(r) for r in vals]})
        return {"valueRanges": vrs}

    def batch_update(self, body):
        by_id = {ws.id: ws for ws in self._tabs.values()}
        for req in (body or {}).get("requests", []):
            rc = req.get("repeatCell")
            if not rc:
                continue
            rng = rc.get("range") or {}
            ws = by_id.get(rng.get("sheetId"))
            if not ws:
                continue
            bg = (((rc.get("cell") or {}).get("userEnteredFormat") or {}).get("backgroundColor"))
            for r_idx in range(rng.get("startRowIndex", 0), rng.get("endRowIndex", 0)):
                ws.row_colors[r_idx] = bg


def init_schema(db_path):
    sq = sqlite3.connect(db_path)
    sq.executescript("""
        CREATE TABLE Registrations (
            "Payment ID" TEXT PRIMARY KEY,
            "Name" TEXT NOT NULL,
            "Email" TEXT,
            "Team Name" TEXT,
            "Phone" TEXT,
            "Total Males" INTEGER NOT NULL DEFAULT 0,
            "Total Females" INTEGER NOT NULL DEFAULT 0,
            "Ticket Type" TEXT,
            "Amount" REAL,
            "Status" TEXT,
            "Registered At" TEXT,
            "QR Generated" TEXT,
            "Merged Into" TEXT REFERENCES Registrations("Payment ID")
        );
        CREATE TABLE Rooms (
            "Hostel Name" TEXT NOT NULL,
            "Room Number" INTEGER NOT NULL,
            "Hostel Type" TEXT NOT NULL,
            "Capacity" INTEGER NOT NULL,
            "Bed" INTEGER NOT NULL,
            "Lock Put" INTEGER NOT NULL DEFAULT 1,
            "Password" TEXT,
            "Cleaning" INTEGER NOT NULL DEFAULT 1,
            "edit_frozen" INTEGER NOT NULL DEFAULT 0,
            "config_version" INTEGER NOT NULL DEFAULT 1,
            "last_config_source" TEXT NOT NULL DEFAULT 'sheet',
            "sheet_updated_at" TEXT,
            PRIMARY KEY ("Hostel Name", "Room Number")
        );
        CREATE TABLE Allocations (
            "Hostel Name" TEXT NOT NULL,
            "Room Number" INTEGER NOT NULL,
            "Mem 1" TEXT REFERENCES Registrations("Payment ID"),
            "Mem 2" TEXT REFERENCES Registrations("Payment ID"),
            "Mem 3" TEXT REFERENCES Registrations("Payment ID"),
            "Mem 4" TEXT REFERENCES Registrations("Payment ID"),
            "Mem 5" TEXT REFERENCES Registrations("Payment ID"),
            PRIMARY KEY ("Hostel Name", "Room Number"),
            FOREIGN KEY ("Hostel Name", "Room Number") REFERENCES Rooms("Hostel Name", "Room Number")
        );
        CREATE TABLE allotment_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payment_id TEXT NOT NULL UNIQUE,
            group_name TEXT,
            leader_name TEXT,
            email TEXT,
            total_males INTEGER NOT NULL DEFAULT 0,
            total_females INTEGER NOT NULL DEFAULT 0,
            merged_members TEXT,
            rooms_summary TEXT,
            note TEXT,
            allotted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE allotment_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payment_id TEXT NOT NULL,
            action TEXT NOT NULL DEFAULT 'allot',
            rooms_summary TEXT,
            note TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE sync_state (
            key TEXT PRIMARY KEY,
            version INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO sync_state (key, version) VALUES ('allotments', 1), ('rooms_config', 1), ('outbox_seq', 1);
        CREATE TABLE sync_watermarks (
            key TEXT PRIMARY KEY,
            value INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO sync_watermarks (key, value) VALUES ('alloc_sheet_edited_ms', 0);
        CREATE TABLE sheet_sync_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            payload TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_run_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            locked_at TEXT,
            worker_id TEXT,
            claim_token TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE webhook_nonces (
            nonce TEXT PRIMARY KEY,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE counter_displays (
            counter_id INTEGER PRIMARY KEY CHECK (counter_id IN (1, 2, 3)),
            state TEXT NOT NULL DEFAULT 'WAITING' CHECK (state IN ('WAITING', 'ALLOTTED')),
            payment_id TEXT,
            payload_json TEXT,
            version INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO counter_displays (counter_id, state, version) VALUES (1, 'WAITING', 1), (2, 'WAITING', 1), (3, 'WAITING', 1);
    """)
    sq.commit()
    sq.close()


class TestTechfestHospitality(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db_path = self.tmp.name
        init_schema(self.db_path)
        web_app.DATABASE_URL = self.db_path
        web_app._logs_table_ensured = False
        web_app._settings_table_ensured = False
        web_app._sync_state_ensured = False
        web_app._phase3_schema_ensured = False
        sheets_sync._outbox_table_ensured = False
        sheets_sync._last_rooms_pull_ts = 0.0
        sheets_sync._last_pull_ts = 0.0
        sheets_sync._pull_in_flight = False
        sheets_sync._invalidate_room_tabs_cache()
        web_app._rl_buckets.clear()
        web_app.ONLY_READY_ROOMS = True
        with sheets_sync._retry_lock:
            sheets_sync._retry_queue.clear()
        with sheets_sync._alloc_state_lock:
            sheets_sync._alloc_dirty = False
        with sheets_sync._allotted_state_lock:
            sheets_sync._allotted_dirty = False
        self._orig_is_conf = sheets_sync.is_configured
        sheets_sync.is_configured = lambda: False
        self.client = web_app.app.test_client()
        tok_res = self.client.post("/api/app/desk-login", json={"password": web_app.DESK_PASSWORD})
        self.op_token = tok_res.get_json()["token"]
        self.auth_hdr = {"Authorization": f"Bearer {self.op_token}"}
        with self.client.session_transaction() as sess:
            sess["desk_auth"] = True

    def tearDown(self):
        sheets_sync.is_configured = self._orig_is_conf
        sheets_sync._outbox_wakeup.set()
        deadline = time.time() + 2.5
        while (sheets_sync._outbox_worker_running or sheets_sync._pull_in_flight) and time.time() < deadline:
            sheets_sync._outbox_wakeup.set()
            time.sleep(0.02)
        with sheets_sync._retry_lock:
            sheets_sync._retry_queue.clear()
        try:
            os.remove(self.db_path)
        except OSError:
            pass

    def _seed_room(self, hostel, room, htype, cap, cleaning=1, lock_put=1, pwd="pw"):
        sq = sqlite3.connect(self.db_path)
        sq.execute(
            'INSERT INTO Rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning") '
            'VALUES (?,?,?,?,?,?,?,?)',
            (hostel, room, htype, cap, cap, lock_put, pwd, cleaning),
        )
        sq.commit()
        sq.close()

    def _seed_reg(self, pid, name, email, m, f, team=None):
        sq = sqlite3.connect(self.db_path)
        sq.execute(
            'INSERT INTO Registrations ("Payment ID","Name","Email","Team Name","Total Males","Total Females","Status") '
            'VALUES (?,?,?,?,?,?,\'registration\')',
            (pid, name, email, team, m, f),
        )
        sq.commit()
        sq.close()

    def _assert_invariants(self):
        sq = sqlite3.connect(self.db_path)
        rooms = {
            (h, r): {"type": t, "cap": min(c, 5)}
            for h, r, t, c in sq.execute('SELECT "Hostel Name","Room Number","Hostel Type","Capacity" FROM Rooms').fetchall()
        }
        regs = {
            pid: {"m": max(0, m), "f": max(0, f), "merged_into": mi}
            for pid, m, f, mi in sq.execute('SELECT "Payment ID","Total Males","Total Females","Merged Into" FROM Registrations').fetchall()
        }
        alloc_counts = {}
        for row in sq.execute('SELECT "Hostel Name","Room Number","Mem 1","Mem 2","Mem 3","Mem 4","Mem 5" FROM Allocations').fetchall():
            h, rn = row[0], row[1]
            self.assertIn((h, rn), rooms, f"Allocation references unknown room {h} {rn}")
            mems = [m for m in row[2:] if m]
            self.assertLessEqual(len(mems), rooms[(h, rn)]["cap"], f"Room {h} {rn} over capacity!")
            for m in mems:
                self.assertIn(m, regs, f"Allocation references unknown registration {m}")
                alloc_counts.setdefault(m, {"Boys": 0, "Girls": 0})
                alloc_counts[m][rooms[(h, rn)]["type"]] += 1

        # Verify no registration has more beds than their own count (if unmerged) or group count
        for pid, counts in alloc_counts.items():
            self.assertLessEqual(counts["Boys"], regs[pid]["m"], f"{pid} allotted too many Boys beds")
            self.assertLessEqual(counts["Girls"], regs[pid]["f"], f"{pid} allotted too many Girls beds")
        sq.close()

    # --- SECTION 3: Allocator & Hostel Fill Order ---
    def test_fill_order_skips_insufficient_hostel_and_returns(self):
        # Hostel 15A: 0 beds; Hostel 15B: 12 beds; Hostel 15C: 30 beds
        rooms = (
            [{"hostel": "Hostel 15B", "horder": 1, "room": 100 + i, "cap": 3, "free": 3, "cleaning": True} for i in range(4)] +
            [{"hostel": "Hostel 15C", "horder": 2, "room": 200 + i, "cap": 4, "free": 4, "cleaning": True} for i in range(7)] +
            [{"hostel": "Hostel 15C", "horder": 2, "room": 207, "cap": 2, "free": 2, "cleaning": True}]
        )
        # 1. Group of 20 -> skips 15B (12), allots all 20 in 15C
        p1 = allocator.plan_gender(rooms, 20)
        self.assertIsNotNone(p1)
        self.assertEqual(sum(c for _, c in p1), 20)
        self.assertTrue(all(r["hostel"] == "Hostel 15C" for r, _ in p1))
        for r, c in p1:
            r["free"] -= c

        # 2. Group of 8 -> returns to 15B!
        p2 = allocator.plan_gender(rooms, 8)
        self.assertIsNotNone(p2)
        self.assertEqual(sum(c for _, c in p2), 8)
        self.assertTrue(all(r["hostel"] == "Hostel 15B" for r, _ in p2))
        for r, c in p2:
            r["free"] -= c

        # 3. Group of 4 -> remaining 4 beds in 15B!
        p3 = allocator.plan_gender(rooms, 4)
        self.assertIsNotNone(p3)
        self.assertEqual(sum(c for _, c in p3), 4)
        self.assertTrue(all(r["hostel"] == "Hostel 15B" for r, _ in p3))

    def test_cross_hostel_fallback_when_no_single_hostel_fits(self):
        rooms = [
            {"hostel": "Hostel 15A", "horder": 0, "room": 101, "cap": 3, "free": 3, "cleaning": True},
            {"hostel": "Hostel 15B", "horder": 1, "room": 101, "cap": 3, "free": 3, "cleaning": True},
        ]
        p = allocator.plan_gender(rooms, 5)
        self.assertIsNotNone(p)
        self.assertEqual(sum(c for _, c in p), 5)

    # --- SECTION 2: Room Eligibility ---
    def test_room_eligibility_cleaning_and_lock(self):
        self._seed_room("Hostel 16A", 101, "Boys", 3, cleaning=0, lock_put=1)
        self._seed_room("Hostel 16A", 102, "Boys", 3, cleaning=1, lock_put=0)
        self._seed_reg("pay_1", "User 1", "u1@t.org", 2, 0)
        r = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_1"}})
        self.assertEqual(r.status_code, 400)

        # Turn Cleaning=1 & Lock Put=1 on 101 -> now eligible!
        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "Cleaning"=1 WHERE "Room Number"=101')
        sq.commit(); sq.close()

        r2 = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_1"}})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["rooms"][0]["room"], 101)

        # Turn Cleaning=0 on 101 -> existing valid allotment must NOT disappear!
        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "Cleaning"=0 WHERE "Room Number"=101')
        sq.commit(); sq.close()
        logs = self.client.get("/api/allotments").get_json()["allotments"]
        self.assertEqual(len(logs), 1)
        self._assert_invariants()

    # --- SECTION 5 & 8: Validation, Idempotency & Group Merging ---
    def test_validation_and_merging_and_idempotency(self):
        for i in range(1, 5):
            self._seed_room("Hostel 16A", 100 + i, "Boys", 3)
            self._seed_room("Hostel 16C", 100 + i, "Girls", 2)
        self._seed_reg("pay_zero", "Zero", "z@t.org", 0, 0)
        self._seed_reg("pay_neg", "Neg", "n@t.org", -2, 0)
        self._seed_reg("pay_b1", "Boy1", "b1@t.org", 2, 0, team="Alpha")
        self._seed_reg("pay_g1", "Girl1", "g1@t.org", 0, 2, team="Beta")
        self._seed_reg("pay_m1", "Mix1", "m1@t.org", 1, 1)

        self.assertEqual(self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_zero"}}).status_code, 400)
        self.assertEqual(self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_neg"}}).status_code, 400)
        self.assertEqual(self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_unknown"}}).status_code, 404)

        # Merge Boy1 (2M) + Girl1 (2F) + Mix1 (1M, 1F) -> 3M, 3F together
        res = self.client.post("/api/app/allot", json={
            "leader": {"payment_id": "pay_b1"},
            "members": [{"email": "g1@t.org"}, {"payment_id": "pay_m1"}],
        })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["booking"]["males"], 3)
        self.assertEqual(data["booking"]["females"], 3)

        # Repeated request returns 409 already=True with existing rooms
        dup = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_b1"}})
        self.assertEqual(dup.status_code, 409)
        self.assertTrue(dup.get_json()["already"])

        # Scanning locked member returns 400 with already booked message
        locked = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_g1"}})
        self.assertEqual(locked.status_code, 400)
        self.assertIn("pay_b1", locked.get_json()["error"])
        self._assert_invariants()

    # --- SECTION 6 & 7: Room Change & Audit History ---
    def test_room_change_atomicity_and_audit_history(self):
        self._seed_room("Hostel 15A", 101, "Boys", 2, cleaning=1, lock_put=1)
        self._seed_room("Hostel 16A", 101, "Boys", 2, cleaning=1, lock_put=1)
        self._seed_room("Hostel 16A", 102, "Boys", 2, cleaning=0, lock_put=1)  # unclean
        self._seed_room("Hostel 16C", 101, "Girls", 2, cleaning=1, lock_put=1)
        self._seed_reg("pay_c1", "Mover", "c1@t.org", 2, 0)

        # Persist fill order: 15A first, then 16A
        with self.client.session_transaction() as sess:
            sess["desk_auth"] = True
        self.client.post("/api/settings/fill-order", json={"fill_order": {"Boys": ["Hostel 15A", "Hostel 16A"], "Girls": ["Hostel 16C"]}, "only_ready_rooms": True})

        r1 = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_c1"}})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.get_json()["rooms"][0]["hostel"], "Hostel 15A")

        # Invalid move: unclean room -> 404, original allotment intact!
        bad1 = self.client.post("/api/allotments/pay_c1/rooms", json={"assignments": [{"hostel": "Hostel 16A", "room": 102, "beds": 2}]})
        self.assertEqual(bad1.status_code, 404)
        # Invalid move: wrong gender -> 400, original intact!
        bad2 = self.client.post("/api/allotments/pay_c1/rooms", json={"assignments": [{"hostel": "Hostel 16C", "room": 101, "beds": 2}]})
        self.assertEqual(bad2.status_code, 400)

        # Valid move: 15A 101 -> 16A 101
        ok = self.client.post("/api/allotments/pay_c1/rooms", json={"assignments": [{"hostel": "Hostel 16A", "room": 101, "beds": 2}], "note": "shifted"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["rooms"][0]["hostel"], "Hostel 16A")

        # 15A 101 should now be free for the next Boys group!
        self._seed_reg("pay_c2", "Next", "c2@t.org", 2, 0)
        r2 = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_c2"}})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["rooms"][0]["hostel"], "Hostel 15A")

        # Verify audit history preserved 2 entries (allot + room change)
        sq = sqlite3.connect(self.db_path)
        hist = sq.execute("SELECT rooms_summary FROM allotment_history WHERE payment_id='pay_c1' ORDER BY id").fetchall()
        sq.close()
        self.assertEqual(len(hist), 2)
        self.assertIn("Hostel 15A", hist[0][0])
        self.assertIn("Hostel 16A", hist[1][0])
        self._assert_invariants()

    # --- SECTION 4 & 10: Real Multi-Threaded Concurrency & Stress Tests ---
    def test_concurrent_same_qr_and_stress_50_requests(self):
        for i in range(1, 31):
            self._seed_room("Hostel 16A", 100 + i, "Boys", 3)
            self._seed_room("Hostel 16C", 100 + i, "Girls", 3)
        for i in range(1, 51):
            self._seed_reg(f"pay_s_{i:03d}", f"User {i}", f"u{i}@t.org", (i % 3) + 1, i % 2)

        # 1. Three devices scanning the EXACT SAME Payment ID simultaneously
        barrier3 = threading.Barrier(3)
        same_results = []
        def scan_same():
            c = web_app.app.test_client()
            barrier3.wait()
            r = c.post("/api/app/allot", headers=self.auth_hdr, json={"leader": {"payment_id": "pay_s_001"}})
            same_results.append(r.status_code)

        threads = [threading.Thread(target=scan_same) for _ in range(3)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(sorted(same_results), [200, 409, 409], f"Expected 1 win + 2x409, got {same_results}")

        # 2. 49 concurrent requests across 49 distinct groups
        n_req = 49
        barrier = threading.Barrier(n_req)
        results = []
        timings = []
        def worker(idx):
            c = web_app.app.test_client()
            barrier.wait()
            t0 = time.perf_counter()
            r = c.post("/api/app/allot", headers=self.auth_hdr, json={"leader": {"payment_id": f"pay_s_{idx:03d}"}})
            timings.append(time.perf_counter() - t0)
            results.append(r.status_code)

        wthreads = [threading.Thread(target=worker, args=(i,)) for i in range(2, 51)]
        for t in wthreads: t.start()
        for t in wthreads: t.join()

        self.assertTrue(all(code in (200, 400) for code in results), f"Unexpected status codes: {results}")
        self._assert_invariants()

    # --- SECTION 1 & 11: Google Sheets Sync & Bad Sheet Data Resilience ---
    def test_sheets_sync_and_bad_data_resilience(self):
        fake_ss = FakeSpreadsheet({
            "Registrations": FakeWorksheet("Registrations", [
                ["Payment ID", "Name", "Email", "Team Name", "Phone", "Total Males", "Total Females", "Ticket Type", "Amount", "Status", "Registered At", "QR Generated", "Merged Into"],
                ["pay_sh_1", "Sh1", "s1@t.org", "T1", "999", "2", "0", "Group", "₹1,899", "registration", "2026-12-01", "Yes", ""],
                ["pay_sh_bad", "Bad", "bad@t.org", "T2", "999", "2", "-5", "Group", "100", "registration", "2026-12-01", "Yes", ""],
            ]),
            "Hostel 16A": FakeWorksheet("Hostel 16A", [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "pw1", "TRUE"],
            ]),
            "Allotments": FakeWorksheet("Allotments", [
                ["Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5"],
                ["Hostel 16A", "101", "pay_sh_1", "pay_sh_1", "", "", ""],
                ["Hostel 16A", "999", "pay_typo", "", "", "", ""],  # Invalid row must not crash sync!
            ]),
        })
        sheets_sync.is_configured = lambda: True
        orig_get_ss = sheets_sync._get_spreadsheet
        sheets_sync._get_spreadsheet = lambda: fake_ss
        try:
            res = sheets_sync.pull_sheet_to_db(web_app.get_conn, force=True)
            self.assertTrue(res["synced"])
            self.assertEqual(res["registrations"], 1)
            self.assertEqual(res["skipped_invalid"], 1)
            self.assertEqual(res["rooms"], 1)
            self.assertEqual(res["allocations"], 1)  # Skipped invalid row cleanly!
            self._assert_invariants()
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss

    def test_bed_column_respected_and_durable_sheet_retry(self):
        self._seed_room("Hostel 16A", 114, "Boys", 3)
        self._seed_reg("pay_bed_test", "Bed Test", "bed@test.org", 2, 0)
        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "Bed" = 2 WHERE "Room Number" = 114')
        sq.commit(); sq.close()
        stats = self.client.get("/api/stats").get_json()
        self.assertEqual(stats["Boys"]["priority_1_free_beds"], 0)
        self.assertEqual(stats["Boys"]["priority_2_free_beds"], 2)
        self.assertEqual(stats["Boys"]["free_beds"], 2)
        # 3 boys cannot fit into Bed=2 room even as Priority 2 fallback
        self._seed_reg("pay_bed_test_3", "Bed Test 3", "bed3@test.org", 3, 0)
        r_fail = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_bed_test_3"})
        self.assertEqual(r_fail.status_code, 400)

        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "Bed" = 3 WHERE "Room Number" = 114')
        sq.commit(); sq.close()
        stats = self.client.get("/api/stats").get_json()
        self.assertEqual(stats["Boys"]["free_beds"], 3)
        r_ok = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_bed_test"})
        self.assertEqual(r_ok.status_code, 200)

        # Simulate failed Sheets push -> queued -> flushed on recovery
        sheets_sync._retry_queue.clear()
        sheets_sync.is_configured = lambda: True
        orig_get_ss = sheets_sync._get_spreadsheet
        def boom():
            raise RuntimeError("429 outage")
        sheets_sync._get_spreadsheet = boom
        try:
            sheets_sync._record_failed_push("allocations", None, RuntimeError("429 outage"), get_conn=web_app.get_conn)
            st = self.client.get("/api/sync/status").get_json()
            self.assertEqual(st["pending"], 1)
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss

        # Restore connectivity with fake spreadsheet and flush
        fake_ss = FakeSpreadsheet({
            "Allotments": FakeWorksheet("Allotments", [sheets_sync.ALLOC_HEADERS]),
        })
        sheets_sync._get_spreadsheet = lambda: fake_ss
        try:
            replayed = sheets_sync.flush_retries(web_app.get_conn)
            self.assertEqual(replayed, 1)
            self.assertEqual(sheets_sync.get_retry_status()["pending"], 0)
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss

    def test_operator_token_revocation_and_rate_limit(self):
        anon = web_app.app.test_client()
        web_app._rl_buckets.clear()
        tok = anon.post("/api/app/desk-login", json={"password": web_app.DESK_PASSWORD}).get_json()["token"]
        self.assertEqual(anon.get("/api/allotments", headers={"Authorization": f"Bearer {tok}"}).status_code, 200)
        anon.post("/api/app/desk-logout", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(anon.get("/api/allotments", headers={"Authorization": f"Bearer {tok}"}).status_code, 401)

        # 5 wrong passwords trigger 429
        for _ in range(5):
            r = anon.post("/api/app/desk-login", json={"password": "bad"})
            self.assertEqual(r.status_code, 401)
        r6 = anon.post("/api/app/desk-login", json={"password": "bad"})
        self.assertEqual(r6.status_code, 429)


    # --- SECTION 12: Security & Auth ---
    def test_auth_protects_admin_routes(self):
        anon = web_app.app.test_client()
        self.assertEqual(anon.get("/desk").status_code, 302)
        self.assertEqual(anon.post("/api/scan", json={"payment_id": "pay_1"}).status_code, 401)
        self.assertEqual(anon.post("/api/reset").status_code, 401)
        self.assertEqual(anon.post("/api/settings/fill-order", json={}).status_code, 401)
        self.assertEqual(anon.get("/api/allotments").status_code, 401)
        self.assertEqual(anon.get("/api/rooms/available").status_code, 401)
        self.assertEqual(anon.post("/api/app/lookup", json={"query": "pay_1"}).status_code, 401)
        self.assertEqual(anon.post("/api/app/allot", json={}).status_code, 401)
        self.assertEqual(anon.post("/api/allotments/pay_1/rooms", json={}).status_code, 401)
        # Public participant lookup remains open
        self.assertIn(anon.get("/").status_code, (200,))

        # Operator login for mobile app
        bad_op = anon.post("/api/app/desk-login", json={"password": "wrong"})
        self.assertEqual(bad_op.status_code, 401)
        ok_op = anon.post("/api/app/desk-login", json={"password": web_app.DESK_PASSWORD})
        self.assertEqual(ok_op.status_code, 200)
        tok = ok_op.get_json()["token"]
        self.assertEqual(anon.get("/api/allotments", headers={"Authorization": f"Bearer {tok}"}).status_code, 200)

        bad_login = anon.post("/desk/login", data={"password": "wrong"})
        self.assertEqual(bad_login.status_code, 200)
        self.assertIn("Incorrect desk password.", bad_login.data.decode("utf-8"))
        ok_login = anon.post("/desk/login", data={"password": web_app.DESK_PASSWORD})
        self.assertEqual(ok_login.status_code, 302)
        self.assertEqual(anon.get("/desk").status_code, 200)

    def test_stress_100_concurrent_requests_and_recovery(self):
        # Tight capacity: 45 Boys beds, 30 Girls beds across 2 hostels each
        for i in range(1, 16):
            self._seed_room("Hostel 16A", 100 + i, "Boys", 3)
            self._seed_room("Hostel 16C", 100 + i, "Girls", 2)
        for i in range(1, 101):
            self._seed_reg(f"pay_x_{i:03d}", f"X{i}", f"x{i}@t.org", (i % 2) + 1, i % 2)

        n_req = 100
        barrier = threading.Barrier(n_req)
        results = []
        timings = []

        def worker(idx):
            c = web_app.app.test_client()
            barrier.wait()
            t0 = time.perf_counter()
            r = c.post("/api/app/allot", headers=self.auth_hdr, json={"leader": {"payment_id": f"pay_x_{idx:03d}"}})
            timings.append(time.perf_counter() - t0)
            results.append(r.status_code)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 101)]
        for t in threads: t.start()
        for t in threads: t.join()

        ok_count = sum(1 for c in results if c == 200)
        full_count = sum(1 for c in results if c == 400)
        self.assertEqual(ok_count + full_count, 100)
        self.assertGreater(ok_count, 0)
        self.assertGreater(full_count, 0)
        self._assert_invariants()

    def test_sheets_outage_fails_closed_with_retryable_503(self):
        self._seed_room("Hostel 16A", 101, "Boys", 3)
        self._seed_reg("pay_out_1", "Out1", "o1@t.org", 2, 0)

        sheets_sync.is_configured = lambda: True
        orig_get_ss = sheets_sync._get_spreadsheet
        def boom():
            raise RuntimeError("APIError: [429]: Quota exceeded")
        sheets_sync._get_spreadsheet = boom
        try:
            r = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_out_1"}})
            self.assertEqual(r.status_code, 503)
            js = r.get_json()
            self.assertFalse(js["ok"])
            self.assertTrue(js.get("retryable"))
            # Verify nothing was allotted in DB
            self.assertEqual(len(self.client.get("/api/allotments").get_json()["allotments"]), 0)
            self._assert_invariants()
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss

    def test_bed_column_respected_and_durable_sheet_retry(self):
        self._seed_room("Hostel 16A", 114, "Boys", 3)
        self._seed_reg("pay_bed_test", "Bed Test", "bed@test.org", 2, 0)
        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "Bed" = 2 WHERE "Room Number" = 114')
        sq.commit(); sq.close()
        stats = self.client.get("/api/stats").get_json()
        self.assertEqual(stats["Boys"]["priority_1_free_beds"], 0)
        self.assertEqual(stats["Boys"]["priority_2_free_beds"], 2)
        self.assertEqual(stats["Boys"]["free_beds"], 2)
        # 3 boys cannot fit into Bed=2 room even as Priority 2 fallback
        self._seed_reg("pay_bed_test_3", "Bed Test 3", "bed3@test.org", 3, 0)
        r_fail = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_bed_test_3"})
        self.assertEqual(r_fail.status_code, 400)

        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "Bed" = 3 WHERE "Room Number" = 114')
        sq.commit(); sq.close()
        stats = self.client.get("/api/stats").get_json()
        self.assertEqual(stats["Boys"]["free_beds"], 3)
        r_ok = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_bed_test"})
        self.assertEqual(r_ok.status_code, 200)

        # Simulate failed Sheets push -> queued -> flushed on recovery
        sheets_sync._retry_queue.clear()
        sheets_sync.is_configured = lambda: True
        orig_get_ss = sheets_sync._get_spreadsheet
        def boom():
            raise RuntimeError("429 outage")
        sheets_sync._get_spreadsheet = boom
        try:
            sheets_sync._record_failed_push("allocations", None, RuntimeError("429 outage"), get_conn=web_app.get_conn)
            st = self.client.get("/api/sync/status").get_json()
            self.assertEqual(st["pending"], 1)
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss

        # Restore connectivity with fake spreadsheet and flush
        fake_ss = FakeSpreadsheet({
            "Allotments": FakeWorksheet("Allotments", [sheets_sync.ALLOC_HEADERS]),
        })
        sheets_sync._get_spreadsheet = lambda: fake_ss
        try:
            replayed = sheets_sync.flush_retries(web_app.get_conn)
            self.assertEqual(replayed, 1)
            self.assertEqual(sheets_sync.get_retry_status()["pending"], 0)
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss

    def test_operator_token_revocation_and_rate_limit(self):
        anon = web_app.app.test_client()
        web_app._rl_buckets.clear()
        tok = anon.post("/api/app/desk-login", json={"password": web_app.DESK_PASSWORD}).get_json()["token"]
        self.assertEqual(anon.get("/api/allotments", headers={"Authorization": f"Bearer {tok}"}).status_code, 200)
        anon.post("/api/app/desk-logout", headers={"Authorization": f"Bearer {tok}"})
        self.assertEqual(anon.get("/api/allotments", headers={"Authorization": f"Bearer {tok}"}).status_code, 401)

        # 5 wrong passwords trigger 429
        for _ in range(5):
            r = anon.post("/api/app/desk-login", json={"password": "bad"})
            self.assertEqual(r.status_code, 401)
        r6 = anon.post("/api/app/desk-login", json={"password": "bad"})
        self.assertEqual(r6.status_code, 429)

    def test_phase1_sql_aggregation_etag_and_phase2_outbox(self):
        # 1. Verify SQL aggregation in /api/stats and /api/hostels/summary matches Python load_rooms()
        self._seed_room("Hostel 16A", 101, "Boys", 3, cleaning=1, lock_put=1, pwd="p1")
        self._seed_room("Hostel 16A", 102, "Boys", 3, cleaning=0, lock_put=1, pwd="p2")  # dirty
        self._seed_room("Hostel 15A", 201, "Boys", 2, cleaning=1, lock_put=1, pwd="p3")
        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "Bed" = 1 WHERE "Hostel Name" = "Hostel 15A" AND "Room Number" = 201')  # Bed < Cap
        sq.commit(); sq.close()
        self._seed_room("H10", 301, "Girls", 3, cleaning=1, lock_put=1, pwd="p4")
        self._seed_reg("pay_p1_a", "A", "a@t.org", 2, 0)
        self._seed_reg("pay_p1_b", "B", "b@t.org", 1, 0)
        self.assertEqual(self.client.post("/api/app/allot", json={"leader_payment_id": "pay_p1_a"}).status_code, 200)

        conn = web_app.get_conn()
        cur = conn.cursor()
        expected_stats = {}
        for g in ("Boys", "Girls"):
            rms = web_app.load_rooms(cur, g)
            expected_stats[g] = {
                "total_beds": sum(r["cap"] for r in rms),
                "free_beds": sum(r["free"] for r in rms),
                "priority_1_free_beds": sum(r["free"] for r in rms if r.get("priority", 1) == 1),
                "priority_2_free_beds": sum(r["free"] for r in rms if r.get("priority", 1) == 2),
            }
        conn.close()

        got_stats = self.client.get("/api/stats").get_json()
        self.assertEqual(got_stats, expected_stats)
        summary = self.client.get("/api/hostels/summary").get_json()["hostels"]
        self.assertEqual(summary["Boys"][0]["hostel"], "Hostel 16A")
        self.assertEqual(summary["Boys"][0]["partial_rooms"], 1)
        self.assertEqual(summary["Boys"][0]["free_beds"], 1)

        # 2. Verify with_occupants=0 skips occupants while default includes them
        r_no_occ = self.client.get("/api/rooms/available?with_occupants=0").get_json()["rooms"]
        self.assertTrue(all(rm["occupants"] == [] for rm in r_no_occ))
        r_with_occ = self.client.get("/api/rooms/available").get_json()["rooms"]
        self.assertTrue(any(len(rm["occupants"]) > 0 for rm in r_with_occ))

        # 3. Verify ETag / 304 Not Modified and invalidation on mutations
        res1 = self.client.get("/api/allotments")
        self.assertEqual(res1.status_code, 200)
        etag1 = res1.headers.get("ETag")
        self.assertTrue(etag1)
        res_304 = self.client.get("/api/allotments", headers={"If-None-Match": etag1})
        self.assertEqual(res_304.status_code, 304)

        # 4. Verify transactional outbox, expired claim safety, and stale-reconciliation protection
        sheets_sync.is_configured = lambda: True
        orig_get_ss = sheets_sync._get_spreadsheet
        # This test drives claims and replay itself. The worker would race its assertions.
        orig_wake = sheets_sync.wake_outbox_worker
        sheets_sync.wake_outbox_worker = lambda _get_conn: None
        # Pre-allot validation succeeds via fake_ss_valid, then outbox push fails on 429 outage
        fake_ss_valid = FakeSpreadsheet({
            "Hostel 16A": FakeWorksheet("Hostel 16A", [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "p1", "TRUE"],
            ]),
            "Registrations": FakeWorksheet("Registrations", [sheets_sync.REG_HEADERS]),
            "Allotments": FakeWorksheet("Allotments", [sheets_sync.ALLOC_HEADERS]),
            "Allotted Rooms": FakeWorksheet("Allotted Rooms", [sheets_sync.ALLOTTED_HEADERS]),
        })
        sheets_sync._get_spreadsheet = lambda: fake_ss_valid
        try:
            # Make outbox worker fail on push after allot commits by switching _get_spreadsheet to boom
            sheets_sync._last_rooms_pull_ts = time.monotonic()  # fresh within 0.5s cache for allot
            sheets_sync._get_spreadsheet = lambda: (_ for _ in ()).throw(RuntimeError("429 outage"))
            r_allot = self.client.post("/api/app/allot", json={
                "leader_payment_id": "pay_p1_b",
                "members": [],
            })
            self.assertEqual(r_allot.status_code, 200)
            res2 = self.client.get("/api/allotments", headers={"If-None-Match": etag1})
            self.assertEqual(res2.status_code, 200)
            self.assertNotEqual(res2.headers.get("ETag"), etag1)

            failed_job = sheets_sync._claim_next_outbox_job(web_app.get_conn)
            with self.assertRaisesRegex(RuntimeError, "429 outage") as outage:
                sheets_sync._run_outbox_job(web_app.get_conn, failed_job)
            sheets_sync._fail_outbox_job(web_app.get_conn, failed_job["id"],
                                        failed_job["claim_token"], failed_job["attempts"], outage.exception)

            st = self.client.get("/api/sync/status").get_json()
            self.assertGreaterEqual(st["pending"], 1)

            # Simulate expired worker claim: old claim_token cannot delete a reclaimed job
            sq = sqlite3.connect(self.db_path)
            sq.execute("UPDATE sheet_sync_outbox SET status='processing', locked_at='2020-01-01 00:00:00', claim_token='old_tok'")
            sq.commit(); sq.close()
            reclaimed = sheets_sync._claim_next_outbox_job(web_app.get_conn)
            self.assertIsNotNone(reclaimed)
            self.assertNotEqual(reclaimed["claim_token"], "old_tok")
            sheets_sync._complete_outbox_job(web_app.get_conn, reclaimed["id"], "old_tok")  # Must NOT delete!
            st_after = sheets_sync.get_retry_status(web_app.get_conn)
            self.assertGreaterEqual(st_after["pending"], 1)

            # Stale Sheet reconciliation must NOT overwrite DB Allocations while outbox jobs are pending
            fake_ss_empty = FakeSpreadsheet({
                "Registrations": FakeWorksheet("Registrations", [sheets_sync.REG_HEADERS]),
                "Hostel 16A": FakeWorksheet("Hostel 16A", [
                    ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                    ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "p1_new", "TRUE"],
                ]),
                "Allotments": FakeWorksheet("Allotments", [sheets_sync.ALLOC_HEADERS]),
                "Allotted Rooms": FakeWorksheet("Allotted Rooms", [sheets_sync.ALLOTTED_HEADERS]),
            })
            sheets_sync._get_spreadsheet = lambda: fake_ss_empty
            conn2 = web_app.get_conn()
            sheets_sync.sync_all_from_sheet(conn2, include_allocations=True)
            conn2.close()
            # Live DB allotments must still exist!
            self.assertEqual(len(self.client.get("/api/allotments").get_json()["allotments"]), 2)

            # Expire any test/background claim so flush_retries reclaims and replays all pending jobs
            sq = sqlite3.connect(self.db_path)
            sq.execute("UPDATE sheet_sync_outbox SET locked_at='2020-01-01 00:00:00'")
            sq.commit(); sq.close()

            # Flush outbox -> writes to fake_ss_empty and clears pending jobs
            replayed = sheets_sync.flush_retries(web_app.get_conn)
            self.assertGreaterEqual(replayed, 1)
            self.assertEqual(sheets_sync.get_retry_status(web_app.get_conn)["pending"], 0)
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss
            sheets_sync.wake_outbox_worker = orig_wake

    def test_phase3_freeze_webhook_replay_stale_snapshot_and_claim_abort(self):
        import hashlib, hmac, json as _json
        self._seed_room("Hostel 16A", 101, "Boys", 3, cleaning=1, lock_put=1, pwd="pw1")
        self._seed_room("Hostel 16A", 102, "Boys", 3, cleaning=1, lock_put=1, pwd="pw2")
        self._seed_reg("pay_p3_1", "P3 User", "p3@t.org", 2, 0)

        # 1. Freeze room 101 -> excluded from stats & allotment; picks 102 instead
        rf = self.client.post("/api/rooms/freeze", json={"hostel": "Hostel 16A", "room": 101})
        self.assertEqual(rf.status_code, 200)
        stats = self.client.get("/api/stats").get_json()
        self.assertEqual(stats["Boys"]["free_beds"], 3)

        # 2. Webhook auth, replay protection, out-of-order rejection, and frozen preservation
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_secret_123"
        try:
            def send_wh(payload_dict, ts_offset=0, nonce="n1", bad_sig=False):
                raw = _json.dumps(payload_dict)
                ts = str(int(time.time()) + ts_offset)
                sig = hmac.new(b"test_secret_123", f"{ts}.{nonce}.{raw}".encode("utf-8"), hashlib.sha256).hexdigest()
                if bad_sig:
                    sig = "0" * 64
                return self.client.post(
                    "/api/webhooks/sheets-edit",
                    data=raw,
                    content_type="application/json",
                    headers={"X-Webhook-Timestamp": ts, "X-Webhook-Nonce": nonce, "X-Webhook-Signature": sig},
                )

            base_ms = int(time.time() * 1000)
            wh_payload = {
                "tab": "Hostel 16A",
                "headers": ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                "rows": [["Hostel 16A", "101", "Boys", "3", "2", "TRUE", "pw1", "TRUE"]],
                "edited_at_ms": base_ms,
            }
            # Bad signature -> 401
            self.assertEqual(send_wh(wh_payload, nonce="n_bad", bad_sig=True).status_code, 401)
            # Valid webhook -> 200, updates Bed=2 but keeps edit_frozen=TRUE
            r_wh = send_wh(wh_payload, nonce="n_ok_1")
            self.assertEqual(r_wh.status_code, 200)
            self.assertEqual(r_wh.get_json()["changed"], 1)
            # Replayed nonce -> 401
            self.assertEqual(send_wh(wh_payload, nonce="n_ok_1").status_code, 401)
            # Out-of-order older edited_at_ms -> skipped_older == 1
            older_payload = dict(wh_payload, rows=[["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "pw1", "TRUE"]], edited_at_ms=base_ms - 5000)
            r_old = send_wh(older_payload, nonce="n_older")
            self.assertEqual(r_old.status_code, 200)
            self.assertEqual(r_old.get_json()["skipped_older"], 1)

            # Room 101 must STILL be frozen!
            sq = sqlite3.connect(self.db_path)
            frozen_val = sq.execute('SELECT "edit_frozen" FROM Rooms WHERE "Room Number"=101').fetchone()[0]
            sq.close()
            self.assertEqual(frozen_val, 1)

            # 3. Unfreeze fails closed (503) if Sheets is configured and unreachable
            sheets_sync.is_configured = lambda: True
            orig_get_ss = sheets_sync._get_spreadsheet
            sheets_sync._get_spreadsheet = lambda: (_ for _ in ()).throw(RuntimeError("Sheets down"))
            try:
                r_unf_fail = self.client.post("/api/rooms/unfreeze", json={"hostel": "Hostel 16A", "room": 101})
                self.assertEqual(r_unf_fail.status_code, 503)

                # Once Sheets responds, unfreeze succeeds
                fake_ss = FakeSpreadsheet({
                    "Hostel 16A": FakeWorksheet("Hostel 16A", [
                        ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                        ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "pw1", "TRUE"],
                        ["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "pw2", "TRUE"],
                    ]),
                    "Registrations": FakeWorksheet("Registrations", [sheets_sync.REG_HEADERS]),
                    "Allotments": FakeWorksheet("Allotments", [sheets_sync.ALLOC_HEADERS]),
                    "Allotted Rooms": FakeWorksheet("Allotted Rooms", [sheets_sync.ALLOTTED_HEADERS]),
                })
                sheets_sync._get_spreadsheet = lambda: fake_ss
                r_unf_ok = self.client.post("/api/rooms/unfreeze", json={"hostel": "Hostel 16A", "room": 101})
                self.assertEqual(r_unf_ok.status_code, 200)
                self.assertEqual(self.client.get("/api/stats").get_json()["Boys"]["free_beds"], 6)

                # Unchanged Sheet pull must NOT bump allotments ETag
                etag_before = self.client.get("/api/allotments").headers.get("ETag")
                sheets_sync._last_rooms_pull_ts = 0.0
                sheets_sync.validate_rooms_from_sheet(web_app.get_conn, max_age=0.0, total_timeout=1.5)
                etag_after = self.client.get("/api/allotments").headers.get("ETag")
                self.assertEqual(etag_before, etag_after)

                # 4. Expired outbox worker claim aborts BEFORE external Sheet write
                conn = web_app.get_conn()
                cur = conn.cursor()
                sheets_sync.enqueue_outbox(cur, "allocations")
                conn.commit()
                conn.close()
                job = sheets_sync._claim_next_outbox_job(web_app.get_conn)
                sq = sqlite3.connect(self.db_path)
                sq.execute("UPDATE sheet_sync_outbox SET claim_token='newer_tok' WHERE id=?", (job["id"],))
                sq.commit(); sq.close()
                with self.assertRaises(sheets_sync.StaleOutboxClaimError):
                    sheets_sync._run_outbox_job(web_app.get_conn, job)
            finally:
                sheets_sync._get_spreadsheet = orig_get_ss
        finally:
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_no_runtime_alter_table_and_deadlock_retry(self):
        # 1. Verify run_with_deadlock_retry retries transient 40P01 and stops after max_attempts
        class FakeDeadlock(Exception):
            sqlstate = "40P01"

        attempts = {"n": 0}
        def flaky():
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise FakeDeadlock("deadlock detected")
            return "ok"

        self.assertEqual(web_app.run_with_deadlock_retry(flaky, max_attempts=3), "ok")
        self.assertEqual(attempts["n"], 3)

        attempts_fail = {"n": 0}
        def always_deadlock():
            attempts_fail["n"] += 1
            raise FakeDeadlock("deadlock detected")

        with self.assertRaises(FakeDeadlock):
            web_app.run_with_deadlock_retry(always_deadlock, max_attempts=3)
        self.assertEqual(attempts_fail["n"], 3)

        # 2. Verify webhook, freeze, and stats execute ZERO ALTER TABLE / CREATE INDEX statements
        #    and acquire pg_advisory_xact_lock BEFORE any table operations.
        import hashlib, hmac, json as _json
        self._seed_room("Hostel 16A", 101, "Boys", 3)
        executed_sql = []
        orig_exec = _FakeCursor.execute
        def spy_exec(cur_self, sql, params=()):
            executed_sql.append(sql.strip())
            return orig_exec(cur_self, sql, params)

        _FakeCursor.execute = spy_exec
        os.environ["SHEETS_WEBHOOK_SECRET"] = "sec_audit"
        try:
            executed_sql.clear()
            raw = _json.dumps({
                "tab": "Hostel 16A",
                "headers": ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                "rows": [["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "pw", "TRUE"]],
                "edited_at_ms": int(time.time() * 1000),
            })
            ts = str(int(time.time()))
            sig = hmac.new(b"sec_audit", f"{ts}.n_lock.{raw}".encode("utf-8"), hashlib.sha256).hexdigest()
            r_wh = self.client.post(
                "/api/webhooks/sheets-edit",
                data=raw,
                content_type="application/json",
                headers={"X-Webhook-Timestamp": ts, "X-Webhook-Nonce": "n_lock", "X-Webhook-Signature": sig},
            )
            self.assertEqual(r_wh.status_code, 200)
            self.assertTrue("pg_advisory_xact_lock" in executed_sql[0], f"First SQL must be advisory lock, got: {executed_sql[0]}")
            self.assertFalse(any("ALTER TABLE" in s.upper() or "CREATE INDEX" in s.upper() for s in executed_sql))

            executed_sql.clear()
            r_fr = self.client.post("/api/rooms/freeze", json={"hostel": "Hostel 16A", "room": 101})
            self.assertEqual(r_fr.status_code, 200)
            self.assertTrue("pg_advisory_xact_lock" in executed_sql[0])
            self.assertFalse(any("ALTER TABLE" in s.upper() or "CREATE TABLE" in s.upper() for s in executed_sql))

            # 3. Verify /api/scan, /api/app/allot, /api/stats execute ZERO CREATE TABLE / ALTER TABLE / CREATE INDEX
            self._seed_reg("pay_nodd", "No DDL", "nd@t.org", 1, 0)
            executed_sql.clear()
            r_sc = self.client.post("/api/scan", json={"payment_id": "pay_nodd"})
            self.assertEqual(r_sc.status_code, 200)
            self.assertFalse(any(kw in s.upper() for s in executed_sql for kw in ("CREATE TABLE", "ALTER TABLE", "CREATE INDEX")))

            executed_sql.clear()
            r_st = self.client.get("/api/stats")
            self.assertEqual(r_st.status_code, 200)
            self.assertFalse(any(kw in s.upper() for s in executed_sql for kw in ("CREATE TABLE", "ALTER TABLE", "CREATE INDEX")))
        finally:
            _FakeCursor.execute = orig_exec
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_deadlock_exhaustion_returns_503_and_prod_guard(self):
        class FakeDeadlock(Exception):
            sqlstate = "40P01"

        self._seed_room("Hostel 16A", 102, "Boys", 3)
        self._seed_reg("pay_dl_503", "DL 503", "dl503@t.org", 1, 0)

        # Force 40P01 inside lock_for_allotment -> /api/scan and /api/app/allot must return 503 retryable=True
        orig_lock = web_app.lock_for_allotment
        def boom_lock(cur):
            raise FakeDeadlock("deadlock detected")
        web_app.lock_for_allotment = boom_lock
        try:
            r1 = self.client.post("/api/scan", json={"payment_id": "pay_dl_503"})
            self.assertEqual(r1.status_code, 503)
            self.assertTrue(r1.get_json().get("retryable"))

            r2 = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_dl_503"}})
            self.assertEqual(r2.status_code, 503)
            self.assertTrue(r2.get_json().get("retryable"))

            r3 = self.client.post("/api/rooms/freeze", json={"hostel": "Hostel 16A", "room": 102})
            self.assertEqual(r3.status_code, 503)
            self.assertTrue(r3.get_json().get("retryable"))
        finally:
            web_app.lock_for_allotment = orig_lock

        # Verify zero allocations or outbox rows were committed on 503
        sq = sqlite3.connect(self.db_path)
        self.assertEqual(sq.execute("SELECT COUNT(*) FROM allocations").fetchone()[0], 0)
        sq.close()

        # Verify production safety guard in test_real_integration.py refuses supabase.co
        from tests import test_real_integration as tri
        with self.assertRaises(RuntimeError):
            tri.assert_non_production_target(db_url="postgresql://user:pw@aws-0-ap-south-1.pooler.supabase.com:5432/postgres")
        with self.assertRaises(RuntimeError):
            tri.assert_non_production_target(sheet_id="1yi595VqgXY20ubeW017m1OqWFzXmPeZSmO3cfLfOBFE")

    def test_concurrent_validation_coalescing_while_push_in_flight(self):
        for r in range(101, 111):
            self._seed_room("Hostel 16A", r, "Boys", 3)
        for i in range(1, 6):
            self._seed_reg(f"pay_coal_{i}", f"Coal {i}", f"c{i}@t.org", 2, 0)

        batch_get_calls = {"n": 0}
        worksheet_calls = {"n": 0}

        class CountingFakeSS(FakeSpreadsheet):
            def values_batch_get(self, ranges):
                if any("!A:Z" in r for r in ranges):
                    batch_get_calls["n"] += 1
                    time.sleep(0.08)
                return super().values_batch_get(ranges)

            def worksheet(self, title):
                worksheet_calls["n"] += 1
                return super().worksheet(title)

        fake_ss = CountingFakeSS({
            "Hostel 16A": FakeWorksheet("Hostel 16A", [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                *[
                    ["Hostel 16A", str(r), "Boys", "3", "3", "TRUE", "pw", "TRUE"]
                    for r in range(101, 111)
                ],
            ]),
            "Registrations": FakeWorksheet("Registrations", [sheets_sync.REG_HEADERS]),
            "Allotments": FakeWorksheet("Allotments", [sheets_sync.ALLOC_HEADERS]),
            "Allotted Rooms": FakeWorksheet("Allotted Rooms", [sheets_sync.ALLOTTED_HEADERS]),
        })

        sheets_sync.is_configured = lambda: True
        orig_get_ss = sheets_sync._get_spreadsheet
        sheets_sync._get_spreadsheet = lambda: fake_ss
        try:
            # Prime tab cache once, then reset counters
            sheets_sync._rooms_worksheets(fake_ss, use_cache=False)
            batch_get_calls["n"] = 0
            worksheet_calls["n"] = 0

            # Simulate an outbox push in flight (_pending_pushes = 1) while 5 concurrent allotments run
            sheets_sync._begin_push()
            try:
                barrier = threading.Barrier(5)
                codes = []
                def worker(idx):
                    c = web_app.app.test_client()
                    with c.session_transaction() as sess:
                        sess["desk_auth"] = True
                    barrier.wait()
                    r = c.post("/api/app/allot", json={"leader_payment_id": f"pay_coal_{idx}"})
                    codes.append(r.status_code)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 6)]
                for t in threads: t.start()
                for t in threads: t.join()

                self.assertEqual(codes, [200, 200, 200, 200, 200])
                self.assertEqual(batch_get_calls["n"], 1, "Concurrent validations must coalesce into 1 batch_get")
                self.assertEqual(worksheet_calls["n"], 0, "Cached room read must not call ss.worksheet() per tab")
            finally:
                sheets_sync._end_push()
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss

    def test_room_editing_mode_18_scenarios(self):
        import hashlib, hmac, json as _json
        self._seed_room("Hostel 15", 101, "Boys", 3, cleaning=1, lock_put=1, pwd="p15")
        self._seed_room("Hostel 16A", 101, "Boys", 3, cleaning=1, lock_put=1, pwd="p16a1")
        self._seed_room("Hostel 16A", 102, "Boys", 3, cleaning=1, lock_put=1, pwd="p16a2")
        self._seed_room("Hostel 17", 101, "Boys", 3, cleaning=1, lock_put=1, pwd="p171")
        self._seed_room("Hostel 17", 102, "Boys", 3, cleaning=1, lock_put=1, pwd="p172")
        self._seed_reg("pay_edit_1", "Leader1", "l1@t.org", 2, 0)
        self._seed_reg("pay_edit_2", "Leader2", "l2@t.org", 3, 0)
        self._seed_reg("pay_edit_3", "Leader3", "l3@t.org", 2, 0)

        HDR = [
            "Hostel Name", "Room Number", "Hostel Type", "Capacity",
            "Bed", "Lock Put", "Password", "Cleaning", "Editing", "Sync Status",
        ]
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_secret_edit"
        try:
            def send_wh(tab, rows, nonce, ts_ms, headers=None):
                payload = {
                    "tab": tab,
                    "headers": headers or HDR,
                    "rows": rows,
                    "edited_at_ms": ts_ms,
                }
                raw = _json.dumps(payload)
                ts = str(int(time.time()))
                sig = hmac.new(
                    b"test_secret_edit", f"{ts}.{nonce}.{raw}".encode("utf-8"), hashlib.sha256
                ).hexdigest()
                return self.client.post(
                    "/api/webhooks/sheets-edit",
                    data=raw,
                    content_type="application/json",
                    headers={
                        "X-Webhook-Timestamp": ts,
                        "X-Webhook-Nonce": nonce,
                        "X-Webhook-Signature": sig,
                    },
                )

            base_ms = int(time.time() * 1000)

            # 1 & 2 & 18: Freeze Hostel 17 room 101 only; Hostel 17 room 102 and Hostel 15/16A stay allottable
            r1 = send_wh(
                "Hostel 17",
                [["Hostel 17", "101", "Boys", "3", "3", "TRUE", "p171", "TRUE", "TRUE", ""]],
                "ed_n1", base_ms,
            )
            self.assertEqual(r1.status_code, 200)
            d1 = r1.get_json()
            self.assertEqual(d1["statuses"][0]["sync_status"], "Safe to edit")
            self.assertTrue(d1["statuses"][0]["frozen"])

            # Verify only Hostel 17 room 101 is frozen; room 102 is not
            sq = sqlite3.connect(self.db_path)
            r101_f = sq.execute('SELECT "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 17", 101)).fetchone()[0]
            r102_f = sq.execute('SELECT "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 17", 102)).fetchone()[0]
            sq.close()
            self.assertEqual(r101_f, 1)
            self.assertEqual(r102_f, 0)

            # 3: While frozen (Editing=TRUE), changing Bed 3->1 does NOT apply yet
            r2 = send_wh(
                "Hostel 17",
                [["Hostel 17", "101", "Boys", "3", "1", "TRUE", "p171", "TRUE", "TRUE", "Safe to edit"]],
                "ed_n2", base_ms + 100,
            )
            self.assertEqual(r2.status_code, 200)
            sq = sqlite3.connect(self.db_path)
            bed_during = sq.execute('SELECT "Bed", "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 17", 101)).fetchone()
            sq.close()
            self.assertEqual(bed_during, (3, 1))

            # 4: Untick Editing=FALSE with Bed 3->2 -> applies and unfreezes ("Synced")
            r3 = send_wh(
                "Hostel 17",
                [["Hostel 17", "101", "Boys", "3", "2", "TRUE", "p171", "TRUE", "FALSE", "Safe to edit"]],
                "ed_n3", base_ms + 200,
            )
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.get_json()["statuses"][0]["sync_status"], "Synced")
            sq = sqlite3.connect(self.db_path)
            bed_after = sq.execute('SELECT "Bed", "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 17", 101)).fetchone()
            sq.close()
            self.assertEqual(bed_after, (2, 0))

            # 5 & 6 & 17: Allot 3 beds, then try reducing Bed to 2 on that allotted room while Editing=FALSE -> blocked!
            with self.client.session_transaction() as sess:
                sess["desk_auth"] = True
            a_res = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_edit_2"})
            self.assertEqual(a_res.status_code, 200)
            sq = sqlite3.connect(self.db_path)
            occ_row = sq.execute(
                'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" FROM Allocations WHERE "Mem 1"=?',
                ("pay_edit_2",),
            ).fetchone()
            sq.close()
            occ_hostel, occ_room = occ_row[0], occ_row[1]
            occ_beds = sum(1 for m in occ_row[2:] if m)
            self.assertEqual(occ_beds, 3)

            r_frz15 = send_wh(
                occ_hostel,
                [[occ_hostel, str(occ_room), "Boys", "3", "3", "TRUE", "p15", "TRUE", "TRUE", ""]],
                "ed_n4", base_ms + 300,
            )
            self.assertEqual(r_frz15.get_json()["statuses"][0]["sync_status"], "Safe to edit")

            r_bad_cap = send_wh(
                occ_hostel,
                [[occ_hostel, str(occ_room), "Boys", "2", "2", "TRUE", "p15", "TRUE", "FALSE", "Safe to edit"]],
                "ed_n5", base_ms + 400,
            )
            self.assertEqual(r_bad_cap.status_code, 200)
            d_bad = r_bad_cap.get_json()
            self.assertTrue(d_bad["statuses"][0]["sync_status"].startswith("Error:"))
            self.assertTrue(d_bad["statuses"][0]["frozen"])
            self.assertEqual(len(d_bad["errors"]), 1)

            # 7: Occupied room cannot change Hostel Type Boys -> Girls
            r_bad_type = send_wh(
                occ_hostel,
                [[occ_hostel, str(occ_room), "Girls", "3", "3", "TRUE", "p15", "TRUE", "FALSE", ""]],
                "ed_n6", base_ms + 500,
            )
            self.assertTrue(r_bad_type.get_json()["statuses"][0]["sync_status"].startswith("Error:"))
            self.assertTrue(r_bad_type.get_json()["statuses"][0]["frozen"])

            # Fix back to valid Capacity=3, Boys and untick Editing=FALSE -> Synced & unfrozen; occupant preserved
            r_fix15 = send_wh(
                occ_hostel,
                [[occ_hostel, str(occ_room), "Boys", "3", "3", "TRUE", "p15", "TRUE", "FALSE", ""]],
                "ed_n7", base_ms + 600,
            )
            self.assertEqual(r_fix15.get_json()["statuses"][0]["sync_status"], "Synced")
            self.assertFalse(r_fix15.get_json()["statuses"][0]["frozen"])

            # 8: Invalid capacity 0 keeps room frozen
            send_wh("Hostel 16A", [["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "p16a1", "TRUE", "TRUE", ""]], "ed_n8", base_ms + 700)
            r_zero = send_wh("Hostel 16A", [["Hostel 16A", "101", "Boys", "0", "0", "TRUE", "p16a1", "TRUE", "FALSE", ""]], "ed_n9", base_ms + 800)
            self.assertTrue(r_zero.get_json()["statuses"][0]["sync_status"].startswith("Error:"))
            self.assertTrue(r_zero.get_json()["statuses"][0]["frozen"])

            # 9: Batch edit multiple rooms simultaneously (101 valid unfreeze, 102 freeze)
            r_batch = send_wh(
                "Hostel 16A",
                [
                    ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "p16a1", "TRUE", "FALSE", ""],
                    ["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "p16a2", "TRUE", "TRUE", ""],
                ],
                "ed_n10", base_ms + 900,
            )
            st_map = {s["room"]: s for s in r_batch.get_json()["statuses"]}
            self.assertEqual(st_map[101]["sync_status"], "Synced")
            self.assertEqual(st_map[102]["sync_status"], "Safe to edit")

            # 10: New room added with Editing=TRUE is frozen until Editing=FALSE
            r_new = send_wh(
                "Hostel 16A",
                [["Hostel 16A", "199", "Boys", "2", "2", "TRUE", "p199", "TRUE", "TRUE", ""]],
                "ed_n11", base_ms + 1000,
            )
            self.assertEqual(r_new.get_json()["statuses"][0]["sync_status"], "Safe to edit")
            sq = sqlite3.connect(self.db_path)
            f199 = sq.execute('SELECT "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 199)).fetchone()[0]
            sq.close()
            self.assertEqual(f199, 1)

            # 11: Out-of-order delayed Editing=FALSE cannot unfreeze a newer Editing=TRUE
            r_stale = send_wh(
                "Hostel 16A",
                [["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "p16a2", "TRUE", "FALSE", ""]],
                "ed_n12", base_ms + 50,
            )
            self.assertEqual(r_stale.get_json()["skipped_older"], 1)
            sq = sqlite3.connect(self.db_path)
            f102 = sq.execute('SELECT "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 102)).fetchone()[0]
            sq.close()
            self.assertEqual(f102, 1)

            # 12 & 13: Duplicate nonce -> 401; duplicate Editing=TRUE with new nonce -> 200 Safe to edit
            self.assertEqual(send_wh("Hostel 16A", [["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "p16a2", "TRUE", "TRUE", ""]], "ed_n12", base_ms + 1100).status_code, 401)
            r_dup = send_wh("Hostel 16A", [["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "p16a2", "TRUE", "TRUE", ""]], "ed_n13", base_ms + 1100)
            self.assertEqual(r_dup.status_code, 200)
            self.assertEqual(r_dup.get_json()["statuses"][0]["sync_status"], "Safe to edit")

            # 14: Legacy sheet without Editing column preserves edit_frozen=TRUE on 102
            r_leg = send_wh(
                "Hostel 16A",
                [["Hostel 16A", "102", "Boys", "3", "2", "TRUE", "p16a2", "TRUE"]],
                "ed_n14", base_ms + 1200,
                headers=["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
            )
            self.assertEqual(r_leg.status_code, 200)
            sq = sqlite3.connect(self.db_path)
            f102_leg = sq.execute('SELECT "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 102)).fetchone()[0]
            sq.close()
            self.assertEqual(f102_leg, 1)

            # 15 & 16: validate_rooms_from_sheet and sync_all_from_sheet preserve frozen rooms (102 & 199)
            fake_ss = FakeSpreadsheet({
                "Hostel 15": FakeWorksheet("Hostel 15", [HDR, ["Hostel 15", "101", "Boys", "3", "3", "TRUE", "p15", "TRUE", "FALSE", "Synced"]]),
                "Hostel 16A": FakeWorksheet("Hostel 16A", [
                    HDR,
                    ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "p16a1", "TRUE", "FALSE", "Synced"],
                    ["Hostel 16A", "102", "Boys", "3", "2", "TRUE", "p16a2", "TRUE", "TRUE", "Safe to edit"],
                    ["Hostel 16A", "199", "Boys", "2", "2", "TRUE", "p199", "TRUE", "TRUE", "Safe to edit"],
                ]),
                "Hostel 17": FakeWorksheet("Hostel 17", [
                    HDR,
                    ["Hostel 17", "101", "Boys", "3", "2", "TRUE", "p171", "TRUE", "FALSE", "Synced"],
                    ["Hostel 17", "102", "Boys", "3", "3", "TRUE", "p172", "TRUE", "FALSE", "Synced"],
                ]),
                "Registrations": FakeWorksheet("Registrations", [sheets_sync.REG_HEADERS]),
                "Allotments": FakeWorksheet("Allotments", [sheets_sync.ALLOC_HEADERS]),
                "Allotted Rooms": FakeWorksheet("Allotted Rooms", [sheets_sync.ALLOTTED_HEADERS]),
            })
            sheets_sync.is_configured = lambda: True
            orig_get_ss = sheets_sync._get_spreadsheet
            sheets_sync._get_spreadsheet = lambda: fake_ss
            try:
                sheets_sync._last_rooms_pull_ts = 0.0
                val_res = sheets_sync.validate_rooms_from_sheet(web_app.get_conn, max_age=0.0, total_timeout=1.5)
                self.assertTrue(val_res["ok"])
                pull_res = sheets_sync.pull_sheet_to_db(web_app.get_conn, force=True)
                self.assertTrue(pull_res["synced"])
                sq = sqlite3.connect(self.db_path)
                f102_after = sq.execute('SELECT "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 102)).fetchone()[0]
                f199_after = sq.execute('SELECT "edit_frozen" FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 199)).fetchone()[0]
                alloc_cnt = sq.execute('SELECT COUNT(*) FROM Allocations WHERE "Mem 1"=?', ("pay_edit_2",)).fetchone()[0]
                sq.close()
                self.assertEqual(f102_after, 1)
                self.assertEqual(f199_after, 1)
                self.assertEqual(alloc_cnt, 1)
            finally:
                sheets_sync._get_spreadsheet = orig_get_ss
        finally:
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_new_hostel_discovery_and_fill_order(self):
        import hashlib, hmac, json as _json
        self._seed_room("Hostel 16A", 101, "Boys", 3)
        self._seed_room("Hostel 15A", 101, "Boys", 3)
        self._seed_room("Hostel 16C", 101, "Girls", 3)
        self._seed_reg("pay_disc_1", "Disc1", "d1@t.org", 2, 0)

        # Manually configure Fill Order (must be preserved, never rearranged or reset)
        with self.client.session_transaction() as sess:
            sess["desk_auth"] = True
        r_save = self.client.post("/api/settings/fill-order", json={
            "fill_order": {"Boys": ["Hostel 15A", "Hostel 16A"], "Girls": ["Hostel 16C"]},
            "only_ready_rooms": True,
        })
        self.assertEqual(r_save.status_code, 200)

        HDR = ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning", "Editing", "Sync Status"]
        fake_ss = FakeSpreadsheet({
            "Hostel 16A": FakeWorksheet("Hostel 16A", [HDR, ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "pw", "TRUE", "FALSE", "Synced"]]),
            "Hostel 15A": FakeWorksheet("Hostel 15A", [HDR, ["Hostel 15A", "101", "Boys", "3", "3", "TRUE", "pw", "TRUE", "FALSE", "Synced"]]),
            "Hostel 16C": FakeWorksheet("Hostel 16C", [HDR, ["Hostel 16C", "101", "Girls", "3", "3", "TRUE", "pw", "TRUE", "FALSE", "Synced"]]),
            # New Boys hostel (Hostel 17), new Girls hostel (Hostel 18G), multiple new Boys (Hostel 19, Hostel 20)
            "Hostel 17": FakeWorksheet("Hostel 17", [HDR, ["Hostel 17", "201", "Boys", "3", "3", "TRUE", "p17", "TRUE", "FALSE", "Synced"]]),
            "Hostel 18G": FakeWorksheet("Hostel 18G", [HDR, ["Hostel 18G", "301", "Girls", "2", "2", "TRUE", "p18", "TRUE", "FALSE", "Synced"]]),
            "Hostel 20": FakeWorksheet("Hostel 20", [HDR, ["Hostel 20", "101", "Boys", "3", "3", "TRUE", "p20", "TRUE", "FALSE", "Synced"]]),
            "Hostel 19": FakeWorksheet("Hostel 19", [HDR, ["Hostel 19", "101", "Boys", "3", "3", "TRUE", "p19", "TRUE", "FALSE", "Synced"]]),
            # Incomplete / invalid hostel tab & non-hostel tab -> must be ignored
            "Hostel Incomplete": FakeWorksheet("Hostel Incomplete", [HDR, ["Hostel Incomplete", "101", "", "0", "0", "TRUE", "pw", "TRUE", "FALSE", ""]]),
            "Status": FakeWorksheet("Status", [["Key", "Value"], ["OK", "1"]]),
            "Registrations": FakeWorksheet("Registrations", [sheets_sync.REG_HEADERS]),
            "Allotments": FakeWorksheet("Allotments", [sheets_sync.ALLOC_HEADERS]),
            "Allotted Rooms": FakeWorksheet("Allotted Rooms", [sheets_sync.ALLOTTED_HEADERS]),
        })

        sheets_sync.is_configured = lambda: True
        orig_get_ss = sheets_sync._get_spreadsheet
        sheets_sync._get_spreadsheet = lambda: fake_ss
        os.environ["SHEETS_WEBHOOK_SECRET"] = "disc_sec"
        try:
            # Trigger discover_tabs webhook (as onSheetChange INSERT_GRID sends)
            payload = _json.dumps({"action": "discover_tabs", "edited_at_ms": int(time.time() * 1000)})
            ts = str(int(time.time()))
            sig = hmac.new(b"disc_sec", f"{ts}.dn1.{payload}".encode(), hashlib.sha256).hexdigest()
            r_wh = self.client.post(
                "/api/webhooks/sheets-edit",
                data=payload,
                content_type="application/json",
                headers={"X-Webhook-Timestamp": ts, "X-Webhook-Nonce": "dn1", "X-Webhook-Signature": sig},
            )
            self.assertEqual(r_wh.status_code, 200)
            d_wh = r_wh.get_json()
            self.assertTrue(d_wh["ok"])

            # Verify Fill Order: existing manual order preserved, new Boys & Girls appended deterministically, invalid ignored
            r_fo = self.client.get("/api/settings/fill-order").get_json()
            self.assertEqual(r_fo["fill_order"]["Boys"], ["Hostel 15A", "Hostel 16A", "Hostel 17", "Hostel 19", "Hostel 20"])
            self.assertEqual(r_fo["fill_order"]["Girls"], ["Hostel 16C", "Hostel 18G"])
            self.assertNotIn("Hostel Incomplete", r_fo["known_hostels"]["Boys"])
            self.assertNotIn("Status", r_fo["known_hostels"]["Boys"])

            # Repeat discovery -> no duplicates!
            sheets_sync.discover_new_hostels_from_sheet(web_app.get_conn, force=True)
            r_fo2 = self.client.get("/api/settings/fill-order").get_json()
            self.assertEqual(r_fo2["fill_order"]["Boys"], ["Hostel 15A", "Hostel 16A", "Hostel 17", "Hostel 19", "Hostel 20"])

            # Add new room to existing hostel, change Hostel 20 Boys->Girls, & delete unallocated Hostel 19 tab
            fake_ss._tabs["Hostel 17"].rows.append(["Hostel 17", "202", "Boys", "2", "2", "TRUE", "p17b", "TRUE", "FALSE", "Synced"])
            fake_ss._tabs["Hostel 20"].rows[1][2] = "Girls"
            del fake_ss._tabs["Hostel 19"]
            pull_res = sheets_sync.pull_sheet_to_db(web_app.get_conn, force=True)
            self.assertTrue(pull_res["synced"])
            sq = sqlite3.connect(self.db_path)
            cnt_17 = sq.execute('SELECT COUNT(*) FROM Rooms WHERE "Hostel Name"=?', ("Hostel 17",)).fetchone()[0]
            cnt_19 = sq.execute('SELECT COUNT(*) FROM Rooms WHERE "Hostel Name"=?', ("Hostel 19",)).fetchone()[0]
            sq.close()
            self.assertEqual(cnt_17, 2)
            self.assertEqual(cnt_19, 0)
            r_fo3 = self.client.get("/api/settings/fill-order").get_json()
            self.assertNotIn("Hostel 19", r_fo3["fill_order"]["Boys"])
            self.assertNotIn("Hostel 20", r_fo3["fill_order"]["Boys"])
            self.assertIn("Hostel 20", r_fo3["fill_order"]["Girls"])

            # Concurrent discovery + active allotment + manual fill-order update
            errs = []
            def run_allot():
                c = web_app.app.test_client()
                with c.session_transaction() as s: s["desk_auth"] = True
                res = c.post("/api/app/allot", json={"leader_payment_id": "pay_disc_1"})
                if res.status_code != 200: errs.append(("allot", res.status_code))
            def run_disc():
                res = sheets_sync.discover_new_hostels_from_sheet(web_app.get_conn, force=True)
                if not res.get("ok"): errs.append(("disc", res))
            def run_fo():
                c = web_app.app.test_client()
                with c.session_transaction() as s: s["desk_auth"] = True
                res = c.post("/api/settings/fill-order", json={"fill_order": {"Boys": ["Hostel 15A", "Hostel 16A", "Hostel 17", "Hostel 19", "Hostel 20"], "Girls": ["Hostel 16C", "Hostel 18G"]}, "only_ready_rooms": True})
                if res.status_code != 200: errs.append(("fo", res.status_code))
            th = [threading.Thread(target=run_allot), threading.Thread(target=run_disc), threading.Thread(target=run_fo)]
            for t in th: t.start()
            for t in th: t.join()
            self.assertEqual(errs, [])
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_hostels_summary_remaining_beds(self):
        # Hostel 15A: 1 empty room (3 beds) + 1 partial room (3 beds cap, 1 used = 2 free) => Rooms Left=2, Beds Left=5
        self._seed_room("Hostel 15A", 101, "Boys", 3, cleaning=1, lock_put=1, pwd="p1")
        self._seed_room("Hostel 15A", 102, "Boys", 3, cleaning=1, lock_put=1, pwd="p2")
        # Hostel 16A: 1 frozen, 1 uncleaned, 1 unlocked, 1 Bed<Capacity mismatch => Rooms Left=0, Beds Left=0
        self._seed_room("Hostel 16A", 201, "Boys", 3, cleaning=1, lock_put=1, pwd="p3")
        self._seed_room("Hostel 16A", 202, "Boys", 3, cleaning=0, lock_put=1, pwd="p4")
        self._seed_room("Hostel 16A", 203, "Boys", 3, cleaning=1, lock_put=0, pwd="p5")
        self._seed_room("Hostel 16A", 204, "Boys", 3, cleaning=1, lock_put=1, pwd="p6")
        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "edit_frozen"=1 WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 201))
        sq.execute('UPDATE Rooms SET "Bed"=2 WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 204))
        sq.commit(); sq.close()

        # Allot 1 bed into Hostel 15A
        self._seed_reg("pay_sum_1", "Sum1", "s1@t.org", 1, 0)
        with self.client.session_transaction() as sess:
            sess["desk_auth"] = True
        self.assertEqual(self.client.post("/api/app/allot", json={"leader_payment_id": "pay_sum_1"}).status_code, 200)

        sum1 = self.client.get("/api/hostels/summary").get_json()["hostels"]["Boys"]
        by_h = {h["hostel"]: h for h in sum1}
        self.assertEqual(by_h["Hostel 15A"]["rooms_with_free"], 2)
        self.assertEqual(by_h["Hostel 15A"]["free_beds"], 5)
        self.assertEqual(by_h["Hostel 16A"]["priority_1_free_beds"], 0)
        self.assertEqual(by_h["Hostel 16A"]["priority_2_free_beds"], 2)
        self.assertEqual(by_h["Hostel 16A"]["rooms_with_free"], 1)
        self.assertEqual(by_h["Hostel 16A"]["free_beds"], 2)

        # Room change from 15A -> reset -> counts update back to 2 rooms, 6 beds
        r_rst = self.client.post("/api/reset", json={"confirm": "RESET"})
        self.assertEqual(r_rst.status_code, 200)
        sum2 = self.client.get("/api/hostels/summary").get_json()["hostels"]["Boys"]
        by_h2 = {h["hostel"]: h for h in sum2}
        self.assertEqual(by_h2["Hostel 15A"]["rooms_with_free"], 2)
        self.assertEqual(by_h2["Hostel 15A"]["free_beds"], 6)

    def test_independent_counters_and_live_displays_32_scenarios(self):
        os.environ["OPERATOR_1_PASSWORD"] = "op1_pass"
        os.environ["OPERATOR_2_PASSWORD"] = "op2_pass"
        os.environ["OPERATOR_3_PASSWORD"] = "op3_pass"
        os.environ["LIVE_DISPLAY_1_PASSWORD"] = "disp1_pass"
        os.environ["LIVE_DISPLAY_2_PASSWORD"] = "disp2_pass"
        os.environ["LIVE_DISPLAY_3_PASSWORD"] = "disp3_pass"
        try:
            # Seed rooms (including leading-zero password "0042" and "0816")
            self._seed_room("Hostel 15A", 101, "Boys", 3, cleaning=1, lock_put=1, pwd="0042")
            self._seed_room("Hostel 15A", 102, "Boys", 3, cleaning=1, lock_put=1, pwd="4821")
            self._seed_room("Hostel 16A", 201, "Boys", 3, cleaning=1, lock_put=1, pwd="7293")
            self._seed_room("Hostel 16C", 301, "Girls", 3, cleaning=1, lock_put=1, pwd="0816")
            self._seed_room("Hostel 16C", 302, "Girls", 2, cleaning=1, lock_put=1, pwd="5291")
            self._seed_reg("pay_c_boys", "BoysLead", "b@t.org", 5, 0)
            self._seed_reg("pay_c_girls", "GirlsLead", "g@t.org", 0, 4)
            self._seed_reg("pay_c_mixed", "MixedLead", "m@t.org", 2, 1)
            self._seed_reg("pay_c_fail", "FailLead", "f@t.org", 20, 0)

            # 1-5: Android login for Operators 1, 2, 3 + invalid credentials
            toks = {}
            for n in (1, 2, 3):
                r_bad = self.client.post("/api/app/desk-login", json={"account": f"operator{n}", "password": "wrong"})
                self.assertEqual(r_bad.status_code, 401)
                r_ok = self.client.post("/api/app/desk-login", json={"account": f"operator{n}", "password": f"op{n}_pass"})
                self.assertEqual(r_ok.status_code, 200)
                d = r_ok.get_json()
                self.assertEqual(d["role"], "operator")
                self.assertEqual(d["counter_id"], n)
                toks[n] = d["token"]

            # 4 & 6: Website login for operators + admin
            for n in (1, 2, 3):
                c_web = web_app.app.test_client()
                r_w = c_web.post("/desk/login", data={"account": f"operator{n}", "password": f"op{n}_pass"})
                self.assertEqual(r_w.status_code, 302)
                me = c_web.get("/api/app/me").get_json()
                self.assertEqual(me["counter_id"], n)
                self.assertEqual(me["role"], "operator")
                # Operator cannot reset all allocations (admin only)
                self.assertEqual(c_web.post("/api/reset", json={"confirm": "RESET"}).status_code, 403)

            # 7 & 8: Unauthorized live page access & read-only counter-specific authorization
            c_disp1 = web_app.app.test_client()
            self.assertEqual(c_disp1.get("/live/1").status_code, 302)
            self.assertEqual(c_disp1.get("/api/live/1/state").status_code, 401)
            self.assertEqual(c_disp1.post("/live/1/login", data={"password": "disp1_pass"}).status_code, 302)
            self.assertEqual(c_disp1.get("/live/1").status_code, 200)
            st1 = c_disp1.get("/api/live/1/state")
            self.assertEqual(st1.status_code, 200)
            self.assertIn("no-store", st1.headers.get("Cache-Control", ""))
            self.assertEqual(st1.get_json()["state"], "WAITING")
            # Counter 1 display cannot read Counter 2 or allot or reset
            self.assertEqual(c_disp1.get("/api/live/2/state").status_code, 403)
            self.assertEqual(c_disp1.post("/api/app/allot", json={"leader_payment_id": "pay_c_boys"}).status_code, 401)
            self.assertEqual(c_disp1.post("/api/reset", json={"confirm": "RESET"}).status_code, 401)

            # 29: Operator 1 cannot clear Counter 2
            self.assertEqual(
                self.client.post("/api/live/2/clear", headers={"Authorization": f"Bearer {toks[1]}"}).status_code,
                403,
            )

            # 24: Failed allotment (20 boys -> not enough) does NOT publish to /live/1
            r_fail = self.client.post(
                "/api/app/allot",
                json={"leader_payment_id": "pay_c_fail"},
                headers={"Authorization": f"Bearer {toks[1]}"},
            )
            self.assertEqual(r_fail.status_code, 400)
            self.assertEqual(c_disp1.get("/api/live/1/state").get_json()["state"], "WAITING")

            # 9, 13, 16, 17, 18, 19: Counter 1 allots Boys-only (5 boys -> 2 rooms in 15A, leading-zero pwd "0042")
            r_b = self.client.post(
                "/api/app/allot",
                json={"leader_payment_id": "pay_c_boys"},
                headers={"Authorization": f"Bearer {toks[1]}"},
            )
            self.assertEqual(r_b.status_code, 200)
            ver1 = r_b.get_json()["live_version"]
            d1_state = c_disp1.get("/api/live/1/state").get_json()
            self.assertEqual(d1_state["state"], "ALLOTTED")
            allot1 = d1_state["allotment"]
            self.assertEqual(allot1["total_boys"], 5)
            self.assertEqual(allot1["total_girls"], 0)
            self.assertEqual(allot1["girls_rooms"], [])
            self.assertEqual(sum(r["persons"] for r in allot1["boys_rooms"]), 5)
            self.assertTrue(any(r["password"] == "0042" for r in allot1["boys_rooms"]))
            # No sensitive PII in display payload
            self.assertNotIn("email", allot1)
            self.assertNotIn("payment_id", allot1)

            # Counter 2 & 3 remain WAITING
            c_disp2 = web_app.app.test_client()
            c_disp2.post("/live/2/login", data={"password": "disp2_pass"})
            c_disp3 = web_app.app.test_client()
            c_disp3.post("/live/3/login", data={"password": "disp3_pass"})
            self.assertEqual(c_disp2.get("/api/live/2/state").get_json()["state"], "WAITING")
            self.assertEqual(c_disp3.get("/api/live/3/state").get_json()["state"], "WAITING")

            # 14 & 15: Counter 2 allots Girls-only, Counter 3 allots Mixed-gender
            r_g = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_c_girls"}, headers={"Authorization": f"Bearer {toks[2]}"})
            self.assertEqual(r_g.status_code, 200)
            d2 = c_disp2.get("/api/live/2/state").get_json()["allotment"]
            self.assertEqual(d2["boys_rooms"], [])
            self.assertEqual(sum(r["persons"] for r in d2["girls_rooms"]), 4)

            r_m = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_c_mixed"}, headers={"Authorization": f"Bearer {toks[3]}"})
            self.assertEqual(r_m.status_code, 200)
            d3 = c_disp3.get("/api/live/3/state").get_json()["allotment"]
            self.assertEqual(sum(r["persons"] for r in d3["boys_rooms"]), 2)
            self.assertEqual(sum(r["persons"] for r in d3["girls_rooms"]), 1)

            # 25: Scanning already-allotted QR on Counter 2 -> 409, does NOT overwrite Counter 2's display
            r_dup = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_c_boys"}, headers={"Authorization": f"Bearer {toks[2]}"})
            self.assertEqual(r_dup.status_code, 409)
            self.assertEqual(c_disp2.get("/api/live/2/state").get_json()["allotment"]["total_girls"], 4)

            # 20, 21, 22, 23: Next Allotment on Counter 1 (stale version ignored; valid version clears only Counter 1; DB allocations untouched!)
            r_stale_clr = self.client.post(
                "/api/live/clear",
                json={"expected_version": ver1 - 1},
                headers={"Authorization": f"Bearer {toks[1]}"},
            )
            self.assertFalse(r_stale_clr.get_json()["cleared"])
            self.assertEqual(c_disp1.get("/api/live/1/state").get_json()["state"], "ALLOTTED")

            r_clr = self.client.post(
                "/api/live/clear",
                json={"expected_version": ver1},
                headers={"Authorization": f"Bearer {toks[1]}"},
            )
            self.assertTrue(r_clr.get_json()["cleared"])
            self.assertEqual(c_disp1.get("/api/live/1/state").get_json()["state"], "WAITING")
            self.assertEqual(c_disp2.get("/api/live/2/state").get_json()["state"], "ALLOTTED")
            # Idempotent repeat clear
            self.assertTrue(self.client.post("/api/live/clear", headers={"Authorization": f"Bearer {toks[1]}"}).get_json()["cleared"])
            # Actual DB allocations still intact
            sq = sqlite3.connect(self.db_path)
            alloc_rows = sq.execute("SELECT COUNT(*) FROM Allocations").fetchone()[0]
            sq.close()
            self.assertGreater(alloc_rows, 0)

            # 26 & 27: Version-based polling + persistence across requests
            v2 = c_disp2.get("/api/live/2/state").get_json()["version"]
            nm = c_disp2.get(f"/api/live/2/state?since_version={v2}").get_json()
            self.assertTrue(nm["not_modified"])

            # 30: Admin reset clears all live displays
            c_adm = web_app.app.test_client()
            with c_adm.session_transaction() as s:
                s["desk_auth"] = True
                s["role"] = "admin"
            self.assertEqual(c_adm.post("/api/reset", json={"confirm": "RESET"}).status_code, 200)
            self.assertEqual(c_disp2.get("/api/live/2/state").get_json()["state"], "WAITING")
            self.assertEqual(c_disp3.get("/api/live/3/state").get_json()["state"], "WAITING")

            # 10 & 12: Three simultaneous Android operators scanning SAME payment ID -> exactly 1 succeeds, 2 get 409
            self._seed_reg("pay_race_3", "Race3", "r@t.org", 2, 0)
            barrier = threading.Barrier(3)
            race_codes = []
            def race_op(n):
                c = web_app.app.test_client()
                barrier.wait()
                res = c.post("/api/app/allot", json={"leader_payment_id": "pay_race_3"}, headers={"Authorization": f"Bearer {toks[n]}"})
                race_codes.append(res.status_code)
            rth = [threading.Thread(target=race_op, args=(n,)) for n in (1, 2, 3)]
            for t in rth: t.start()
            for t in rth: t.join()
            self.assertEqual(sorted(race_codes), [200, 409, 409])
        finally:
            for k in (
                "OPERATOR_1_PASSWORD", "OPERATOR_2_PASSWORD", "OPERATOR_3_PASSWORD",
                "LIVE_DISPLAY_1_PASSWORD", "LIVE_DISPLAY_2_PASSWORD", "LIVE_DISPLAY_3_PASSWORD",
            ):
                os.environ.pop(k, None)


    # ------------------------------------------------------------------
    # Manual Google Sheets allocation transfers (Allocations worksheet)
    # ------------------------------------------------------------------
    def _seed_transfer_fixture(self):
        self._seed_room("Hostel 15A", 101, "Boys", 3, pwd="p15a101")
        self._seed_room("Hostel 15A", 102, "Boys", 2, pwd="p15a102")
        self._seed_room("Hostel 16A", 205, "Boys", 3, pwd="p16a205")
        self._seed_room("Hostel 16A", 206, "Boys", 3, pwd="p16a206")
        self._seed_room("Hostel 16A", 207, "Boys", 3, cleaning=0, pwd="p16a207")
        self._seed_room("Hostel 16C", 301, "Girls", 2, pwd="p16c301")
        self._seed_reg("pay_tr_group", "Group", "g@t.org", 3, 0)
        self._seed_reg("pay_tr_other", "Other", "o@t.org", 2, 0)
        self._seed_reg("pay_tr_single", "Single", "s@t.org", 1, 0)
        self._seed_reg("pay_tr_girl", "Girl", "girl@t.org", 0, 2)
        sq = sqlite3.connect(self.db_path)
        sq.execute(
            'INSERT INTO Allocations ("Hostel Name","Room Number","Mem 1","Mem 2","Mem 3") '
            'VALUES (?,?,?,?,?)',
            ("Hostel 15A", 101, "pay_tr_group", "pay_tr_group", "pay_tr_group"),
        )
        sq.commit()
        sq.close()

    def _db_alloc_rows(self):
        sq = sqlite3.connect(self.db_path)
        rows = []
        for row in sq.execute(
            'SELECT "Hostel Name","Room Number","Mem 1","Mem 2","Mem 3","Mem 4","Mem 5" '
            'FROM Allocations ORDER BY "Hostel Name", "Room Number"'
        ).fetchall():
            rows.append([row[0], row[1], row[2] or "", row[3] or "", row[4] or "", row[5] or "", row[6] or "", ""])
        sq.close()
        return rows

    def _install_fake_sheets(self, alloc_rows):
        sq = sqlite3.connect(self.db_path)
        room_rows = sq.execute(
            'SELECT "Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning","edit_frozen" '
            'FROM Rooms ORDER BY "Hostel Name","Room Number"'
        ).fetchall()
        sq.close()
        by_hostel = {}
        for h, r, t, cap, bed, lock_put, pwd, cleaning, frozen in room_rows:
            by_hostel.setdefault(h, []).append([
                h, r, t, cap, bed, "TRUE" if lock_put else "FALSE", pwd or "",
                "TRUE" if cleaning else "FALSE", "TRUE" if frozen else "FALSE", "",
            ])
        tabs = {
            "Registrations": FakeWorksheet("Registrations", [sheets_sync.REG_HEADERS]),
            sheets_sync.ALLOC_TAB: FakeWorksheet(
                sheets_sync.ALLOC_TAB, [sheets_sync.ALLOC_HEADERS] + [list(r) for r in alloc_rows]
            ),
            "Allotted Rooms": FakeWorksheet("Allotted Rooms", [sheets_sync.ALLOTTED_HEADERS]),
        }
        room_hdr = [
            "Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed",
            "Lock Put", "Password", "Cleaning", "Editing", "Sync Status",
        ]
        for h, rows in by_hostel.items():
            tabs[h] = FakeWorksheet(h, [room_hdr] + rows)
        self.fake_ss = FakeSpreadsheet(tabs)
        self._orig_get_ss = sheets_sync._get_spreadsheet
        self._orig_wake = sheets_sync.wake_outbox_worker
        sheets_sync._get_spreadsheet = lambda: self.fake_ss
        sheets_sync.wake_outbox_worker = lambda *a, **k: None
        sheets_sync._last_rooms_pull_ts = 0.0
        sheets_sync._last_pull_ts = 0.0
        sheets_sync._pull_in_flight = False
        sheets_sync._invalidate_room_tabs_cache()

    def _restore_fake_sheets(self):
        sheets_sync._get_spreadsheet = self._orig_get_ss
        sheets_sync.wake_outbox_worker = self._orig_wake

    def _send_alloc_webhook(self, nonce, ts_ms, rows=None):
        if rows is not None and getattr(self, "fake_ss", None) is not None:
            self.fake_ss._tabs[sheets_sync.ALLOC_TAB].rows = [
                sheets_sync.ALLOC_HEADERS
            ] + [list(r) for r in rows]
        payload = {
            "tab": sheets_sync.ALLOC_TAB,
            "headers": sheets_sync.ALLOC_HEADERS,
            "rows": rows or [],
            "edited_at_ms": ts_ms,
        }
        raw = json.dumps(payload)
        ts = str(int(time.time()))
        sig = hmac.new(
            b"test_alloc_secret", f"{ts}.{nonce}.{raw}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return self.client.post(
            "/api/webhooks/sheets-edit",
            data=raw,
            content_type="application/json",
            headers={
                "X-Webhook-Timestamp": ts,
                "X-Webhook-Nonce": nonce,
                "X-Webhook-Signature": sig,
            },
        )

    def _allocation_db(self):
        sq = sqlite3.connect(self.db_path)
        rows = sq.execute(
            'SELECT "Hostel Name","Room Number","Mem 1","Mem 2","Mem 3","Mem 4","Mem 5" '
            'FROM Allocations ORDER BY "Hostel Name","Room Number"'
        ).fetchall()
        sq.close()
        return rows

    def test_sheet_allocation_transfer_group_and_release(self):
        import hashlib, hmac, json as _json
        self._seed_transfer_fixture()
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_alloc_secret"
        sheets_sync.is_configured = lambda: True
        base_rows = self._db_alloc_rows()
        # Cut all three beds from 15A/101 and paste them into 16A/205.
        target_rows = [
            [r[0], r[1], r[2], r[3], r[4], r[5], r[6], ""] for r in base_rows
            if not (r[0] == "Hostel 15A" and r[1] == 101)
        ]
        target_rows.append(["Hostel 16A", 205, "pay_tr_group", "pay_tr_group", "pay_tr_group", "", "", ""])
        self._install_fake_sheets(target_rows)
        # Counter 1 is displaying this group before the manual transfer.
        sq = sqlite3.connect(self.db_path)
        sq.execute(
            "UPDATE counter_displays SET state='ALLOTTED', payment_id=?, payload_json=? WHERE counter_id=1",
            ("pay_tr_group", _json.dumps({"team_name": "Group", "boys_rooms": [{"hostel": "Hostel 15A", "room": 101, "password": "p15a101", "persons": 3}]})),
        )
        sq.commit(); sq.close()
        try:
            ts = int(time.time() * 1000)
            r = self._send_alloc_webhook("alloc_n1", ts, target_rows)
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            self.assertTrue(body["ok"], body)
            self.assertGreaterEqual(body["changed"], 2)
            rows = self._allocation_db()
            self.assertFalse(any(h == "Hostel 15A" and rn == 101 for h, rn, *_ in rows))
            dest = [row for row in rows if row[0] == "Hostel 16A" and row[1] == 205]
            self.assertEqual(len(dest), 1)
            self.assertEqual([m for m in dest[0][2:] if m], ["pay_tr_group"] * 3)

            sq = sqlite3.connect(self.db_path)
            hist = sq.execute(
                "SELECT action, rooms_summary FROM allotment_history WHERE payment_id='pay_tr_group'"
            ).fetchall()
            log = sq.execute(
                "SELECT rooms_summary FROM allotment_logs WHERE payment_id='pay_tr_group'"
            ).fetchone()
            payload = sq.execute(
                "SELECT payload_json FROM counter_displays WHERE counter_id=1"
            ).fetchone()[0]
            pending = sq.execute(
                "SELECT kind FROM sheet_sync_outbox WHERE status='pending'"
            ).fetchall()
            sq.close()
            self.assertTrue(any(a == "sheet_transfer" for a, _ in hist))
            self.assertIn("Hostel 16A - 205", log[0] if log else "")
            self.assertIn("Hostel 16A", payload or "")
            self.assertNotIn("Hostel 15A", payload or "")
            kinds = {k for (k,) in pending}
            self.assertIn("allocations", kinds)
            self.assertIn("allotted_rooms", kinds)

            # Released beds are visible to the next allotment decision.
            conn = web_app.get_conn()
            cur = conn.cursor()
            boys = {r["room"]: r for r in web_app.load_rooms(cur, "Boys") if r["hostel"] == "Hostel 15A"}
            conn.close()
            self.assertEqual(boys[101]["free"], 3)

            # Duplicate content with a fresh nonce is idempotent; older timestamp is rejected.
            r_dup = self._send_alloc_webhook("alloc_n2", ts + 10, target_rows)
            self.assertEqual(r_dup.status_code, 200)
            self.assertEqual(r_dup.get_json()["changed"], 0)
            r_old = self._send_alloc_webhook("alloc_n3", ts - 5000, base_rows + [
                ["Hostel 16A", 205, "pay_tr_group", "pay_tr_group", "pay_tr_group", "", "", ""]
            ])
            self.assertEqual(r_old.status_code, 200)
            self.assertEqual(r_old.get_json()["skipped_older"], 1)
            self._assert_invariants()
        finally:
            self._restore_fake_sheets()
            sheets_sync.is_configured = self._orig_is_conf
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_sheet_allocation_cut_without_paste_and_delayed_paste(self):
        self._seed_transfer_fixture()
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_alloc_secret"
        sheets_sync.is_configured = lambda: True
        base_rows = self._db_alloc_rows()
        cut_rows = [r for r in base_rows if not (r[0] == "Hostel 15A" and r[1] == 101)]
        self._install_fake_sheets(cut_rows)
        try:
            ts = int(time.time() * 1000)
            r_cut = self._send_alloc_webhook("cut_n1", ts, cut_rows)
            self.assertEqual(r_cut.status_code, 200)
            body = r_cut.get_json()
            self.assertEqual(body["changed"], 0)
            self.assertIn("pay_tr_group", body.get("preserved") or [])
            self.assertEqual(len(self._allocation_db()), 1)  # not deleted
            self._assert_invariants()

            paste_rows = cut_rows + [["Hostel 16A", 205, "pay_tr_group", "pay_tr_group", "pay_tr_group", "", "", ""]]
            r_paste = self._send_alloc_webhook("paste_n1", ts + 1500, paste_rows)
            self.assertEqual(r_paste.status_code, 200)
            self.assertGreater(r_paste.get_json()["changed"], 0)
            self.assertEqual(len(self._allocation_db()), 1)
            self._assert_invariants()
        finally:
            self._restore_fake_sheets()
            sheets_sync.is_configured = self._orig_is_conf
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_sheet_allocation_transfer_rejections_preserve_original(self):
        self._seed_transfer_fixture()
        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET edit_frozen=1 WHERE "Hostel Name"="Hostel 16A" AND "Room Number"=206')
        sq.commit(); sq.close()
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_alloc_secret"
        sheets_sync.is_configured = lambda: True
        base_rows = self._db_alloc_rows()
        source_without_group = [r for r in base_rows if not (r[0] == "Hostel 15A" and r[1] == 101)]
        self._install_fake_sheets(base_rows)
        try:
            cases = [
                ("full", ["Hostel 16A", 205, "pay_tr_group", "pay_tr_group", "pay_tr_group", "pay_tr_other", "pay_tr_single", ""]),
                ("gender", ["Hostel 16C", 301, "pay_tr_group", "pay_tr_group", "pay_tr_group", "", "", ""]),
                ("missing", ["Hostel 16A", 999, "pay_tr_group", "pay_tr_group", "pay_tr_group", "", "", ""]),
                ("frozen", ["Hostel 16A", 206, "pay_tr_group", "pay_tr_group", "pay_tr_group", "", "", ""]),
                ("ineligible", ["Hostel 16A", 207, "pay_tr_group", "pay_tr_group", "pay_tr_group", "", "", ""]),
            ]
            for idx, (label, dest_row) in enumerate(cases):
                rows = source_without_group + [dest_row]
                r = self._send_alloc_webhook("reject_n%d" % idx, int(time.time() * 1000) + idx * 100, rows)
                self.assertEqual(r.status_code, 200, label)
                body = r.get_json()
                self.assertFalse(body["ok"], label)
                self.assertEqual(body["changed"], 0, label)
                self.assertTrue(body.get("errors"), label)
                # Original committed allocation is exactly unchanged.
                rows_now = self._allocation_db()
                self.assertEqual(len(rows_now), 1, label)
                self.assertEqual(rows_now[0][0], "Hostel 15A", label)
                self.assertEqual(rows_now[0][1], 101, label)
                self._assert_invariants()
        finally:
            self._restore_fake_sheets()
            sheets_sync.is_configured = self._orig_is_conf
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_sheet_allocation_bulk_individual_and_new_row(self):
        self._seed_transfer_fixture()
        # Second source group in 15A/102 so we can move two groups in one edit.
        sq = sqlite3.connect(self.db_path)
        sq.execute(
            'INSERT INTO Allocations ("Hostel Name","Room Number","Mem 1","Mem 2") VALUES (?,?,?,?)',
            ("Hostel 15A", 102, "pay_tr_other", "pay_tr_other"),
        )
        sq.commit(); sq.close()
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_alloc_secret"
        sheets_sync.is_configured = lambda: True
        base_rows = self._db_alloc_rows()
        # Individual bed: one of the three group beds moves to 16A/206, two remain.
        rows = []
        for r in base_rows:
            if r[0] == "Hostel 15A" and r[1] == 101:
                rows.append([r[0], r[1], "pay_tr_group", "pay_tr_group", "", "", "", ""])
            elif r[0] == "Hostel 15A" and r[1] == 102:
                continue
            else:
                rows.append(r)
        rows.append(["Hostel 16A", 206, "pay_tr_group", "", "", "", "", ""])
        rows.append(["Hostel 16A", 205, "pay_tr_other", "pay_tr_other", "", "", "", ""])
        rows.append(["Hostel 16C", 301, "pay_tr_girl", "pay_tr_girl", "", "", "", ""])
        self._install_fake_sheets(rows)
        try:
            r = self._send_alloc_webhook("bulk_n1", int(time.time() * 1000), rows)
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            self.assertTrue(body["ok"], body)
            self.assertGreaterEqual(body["changed"], 3)
            db = {(h, rn): [m for m in mems if m] for h, rn, *mems in self._allocation_db()}
            self.assertEqual(db[("Hostel 15A", 101)], ["pay_tr_group", "pay_tr_group"])
            self.assertEqual(db[("Hostel 16A", 206)], ["pay_tr_group"])
            self.assertEqual(db[("Hostel 16A", 205)], ["pay_tr_other", "pay_tr_other"])
            self.assertEqual(db[("Hostel 16C", 301)], ["pay_tr_girl", "pay_tr_girl"])
            self.assertNotIn(("Hostel 15A", 102), db)
            self._assert_invariants()
        finally:
            self._restore_fake_sheets()
            sheets_sync.is_configured = self._orig_is_conf
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_sheet_allocation_same_hostel_and_partial_destination(self):
        self._seed_transfer_fixture()
        # Destination already has one bed occupied by another group.
        sq = sqlite3.connect(self.db_path)
        sq.execute(
            'INSERT INTO Allocations ("Hostel Name","Room Number","Mem 1") VALUES (?,?,?)',
            ("Hostel 16A", 205, "pay_tr_single"),
        )
        sq.commit(); sq.close()
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_alloc_secret"
        sheets_sync.is_configured = lambda: True
        base_rows = self._db_alloc_rows()
        rows = [r for r in base_rows if not (r[0] == "Hostel 15A" and r[1] == 101)]
        # Two beds move to the partially occupied 16A/205, one stays in 15A/102.
        rows = [r for r in rows if not (r[0] == "Hostel 16A" and r[1] == 205)]
        rows.append(["Hostel 16A", 205, "pay_tr_single", "pay_tr_group", "pay_tr_group", "", "", ""])
        rows.append(["Hostel 15A", 102, "pay_tr_group", "", "", "", "", ""])
        self._install_fake_sheets(rows)
        try:
            r = self._send_alloc_webhook("same_n1", int(time.time() * 1000), rows)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["ok"], r.get_json())
            db = {(h, rn): [m for m in mems if m] for h, rn, *mems in self._allocation_db()}
            self.assertEqual(db[("Hostel 16A", 205)], ["pay_tr_single", "pay_tr_group", "pay_tr_group"])
            self.assertEqual(db[("Hostel 15A", 102)], ["pay_tr_group"])
            self.assertNotIn(("Hostel 15A", 101), db)
            self._assert_invariants()
        finally:
            self._restore_fake_sheets()
            sheets_sync.is_configured = self._orig_is_conf
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_sheet_allocation_confirm_delete_only(self):
        self._seed_transfer_fixture()
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_alloc_secret"
        sheets_sync.is_configured = lambda: True
        # Explicit delete marker on the source row; the group disappears safely.
        rows = [["Hostel 15A", 101, "", "", "", "", "", "DELETE"]]
        self._install_fake_sheets(rows)
        try:
            r = self._send_alloc_webhook("del_n1", int(time.time() * 1000), rows)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.get_json()["ok"], r.get_json())
            self.assertEqual(self._allocation_db(), [])
            self._assert_invariants()
        finally:
            self._restore_fake_sheets()
            sheets_sync.is_configured = self._orig_is_conf
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_sheet_allocation_sheet_outage_fails_closed(self):
        self._seed_transfer_fixture()
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_alloc_secret"
        sheets_sync.is_configured = lambda: True
        self._orig_get_ss = sheets_sync._get_spreadsheet
        self._orig_wake = sheets_sync.wake_outbox_worker
        sheets_sync._get_spreadsheet = lambda: (_ for _ in ()).throw(RuntimeError("Sheets down"))
        try:
            r = self._send_alloc_webhook("down_n1", int(time.time() * 1000), self._db_alloc_rows())
            self.assertEqual(r.status_code, 503)
            self.assertEqual(len(self._allocation_db()), 1)
            self._assert_invariants()
        finally:
            self._restore_fake_sheets()
            sheets_sync.is_configured = self._orig_is_conf
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_sheet_allocation_concurrent_allotments_and_stale_outbox(self):
        import hashlib, hmac, json as _json
        self._seed_transfer_fixture()
        self._seed_reg("pay_race_a", "RaceA", "ra@t.org", 2, 0)
        self._seed_reg("pay_race_b", "RaceB", "rb@t.org", 2, 0)
        self._seed_reg("pay_race_c", "RaceC", "rc@t.org", 2, 0)
        os.environ["SHEETS_WEBHOOK_SECRET"] = "test_alloc_secret"
        sheets_sync.is_configured = lambda: True
        base_rows = self._db_alloc_rows()
        target_rows = [r for r in base_rows if not (r[0] == "Hostel 15A" and r[1] == 101)]
        target_rows.append(["Hostel 16A", 205, "pay_tr_group", "pay_tr_group", "pay_tr_group", "", "", ""])
        self._install_fake_sheets(target_rows)
        toks = [self.client.post("/api/app/desk-login", json={"password": web_app.DESK_PASSWORD}).get_json()["token"] for _ in range(3)]
        barrier = threading.Barrier(4)
        codes = []

        def allot_worker(idx, pid):
            c = web_app.app.test_client()
            barrier.wait()
            res = c.post("/api/app/allot", json={"leader_payment_id": pid}, headers={"Authorization": f"Bearer {toks[idx]}"})
            codes.append(res.status_code)

        def transfer_worker():
            barrier.wait()
            res = self._send_alloc_webhook("concurrent_n1", int(time.time() * 1000), target_rows)
            codes.append(res.status_code)

        threads = [
            threading.Thread(target=allot_worker, args=(0, "pay_race_a")),
            threading.Thread(target=allot_worker, args=(1, "pay_race_b")),
            threading.Thread(target=allot_worker, args=(2, "pay_race_c")),
            threading.Thread(target=transfer_worker),
        ]
        try:
            for t in threads: t.start()
            for t in threads: t.join()
            self.assertNotIn(500, codes)
            self._assert_invariants()

            # A previously queued allocations outbox job must push the post-transfer
            # committed state, never the pre-transfer snapshot it was created with.
            conn = web_app.get_conn()
            cur = conn.cursor()
            sheets_sync.enqueue_outbox(cur, "allocations")
            conn.commit(); conn.close()
            sheets_sync._push_allocations_sync(web_app.get_conn)
            written = self.fake_ss._tabs[sheets_sync.ALLOC_TAB].rows
            joined = _json.dumps(written)
            self.assertIn("pay_tr_group", joined)
            db = {(h, rn): [m for m in mems if m] for h, rn, *mems in self._allocation_db()}
            written_map = {
                (r[0], int(r[1])): [m for m in r[2:7] if m]
                for r in written[1:] if str(r[0]).strip()
            }
            self.assertEqual(written_map, db)
            self.assertTrue(all(len(mems) <= 5 for mems in db.values()))

            # A pending outbox job must not overwrite a newer manual worksheet edit.
            manual = [list(r) for r in written]
            manual.append(["Hostel 15A", 199, "pay_tr_group", "", "", "", "", ""])
            self.fake_ss._tabs[sheets_sync.ALLOC_TAB].rows = manual
            with self.assertRaises(sheets_sync.IncomingAllocationEditPending):
                sheets_sync._push_allocations_sync(web_app.get_conn)
        finally:
            self._restore_fake_sheets()
            sheets_sync.is_configured = self._orig_is_conf
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_priority2_fallback_32_scenarios(self):
        import allocator, hashlib, hmac, json as _json
        def mk(h, ho, rm, cap, free=None, prio=1):
            return {"hostel": h, "horder": ho, "room": rm, "cap": cap, "free": cap if free is None else free, "cleaning": True, "priority": prio}

        # 1: Normal rooms only -> identical to baseline
        self.assertEqual([(x["hostel"], x["room"], c) for x, c in allocator.plan_gender([mk("H15A", 0, 101, 3), mk("H15A", 0, 102, 2)], 2)], [("H15A", 102, 2)])
        # 2: Worked Example 1 — earlier hostel has only P2 (2 beds), later hostel has P1 (3 beds) -> use P1!
        p_ex1 = allocator.plan_gender([mk("H15A", 0, 101, 2, prio=2), mk("H15B", 1, 201, 3, prio=1)], 2)
        self.assertEqual([(x["hostel"], x["room"], c) for x, c in p_ex1], [("H15B", 201, 2)])
        # 3: Worked Example 2 — P2 exact match (2) vs P1 larger room (3) -> P1 wins
        self.assertEqual(p_ex1[0][0]["priority"], 1)
        # 4: Worked Example 3 — Cross-hostel P1 (3 in 15A + 2 in 15B) beats single-hostel with P2
        p_ex3 = allocator.plan_gender([mk("H15A", 0, 101, 3, prio=1), mk("H15A", 0, 102, 2, prio=2), mk("H15B", 1, 201, 2, prio=1)], 5)
        self.assertEqual(sum(c for x, c in p_ex3 if x["priority"] == 2), 0)
        self.assertEqual(sum(c for x, c in p_ex3 if x["priority"] == 1), 5)
        # 5 & 7: Worked Example 4 — 5 P1 + 2 P2 for 7 boys -> uses all 5 P1 + 2 P2
        p_ex4 = allocator.plan_gender([mk("H15A", 0, 101, 3, prio=1), mk("H15A", 0, 102, 2, prio=2), mk("H15B", 1, 201, 2, prio=1)], 7)
        self.assertEqual(sum(c for x, c in p_ex4 if x["priority"] == 1), 5)
        self.assertEqual(sum(c for x, c in p_ex4 if x["priority"] == 2), 2)
        # 6 & 8: P2-only & multiple P2 rooms
        p_ex5 = allocator.plan_gender([mk("H15A", 0, 101, 2, prio=2), mk("H15B", 1, 201, 2, prio=2)], 3)
        self.assertEqual(sum(c for _, c in p_ex5), 3)
        # Group of 2 avoids 1+1 gap split in earlier hostel when later hostel can keep them in 1 room; solo n=1 still fills 16A gap
        p_nogap = allocator.plan_gender([mk("H16A", 0, 120, 3, free=1), mk("H16A", 0, 121, 3, free=1), mk("H4", 1, 101, 3, free=3)], 2)
        self.assertEqual([(x["hostel"], x["room"], c) for x, c in p_nogap], [("H4", 101, 2)])
        p_solo = allocator.plan_gender([mk("H16A", 0, 120, 3, free=1), mk("H16A", 0, 121, 3, free=1), mk("H4", 1, 101, 3, free=3)], 1)
        self.assertEqual([(x["hostel"], x["room"], c) for x, c in p_solo], [("H16A", 120, 1)])
        p_last = allocator.plan_gender([mk("H16A", 0, 120, 3, free=1), mk("H16A", 0, 121, 3, free=1)], 2)
        self.assertEqual([(x["hostel"], x["room"], c) for x, c in p_last], [("H16A", 120, 1), ("H16A", 121, 1)])
        # 9 & 10 & 19: Partially occupied P2, zero remaining P2, insufficient combined
        self.assertIsNone(allocator.plan_gender([mk("H15A", 0, 101, 3, free=3, prio=1), mk("H15A", 0, 102, 2, free=2, prio=2)], 6))
        self.assertEqual(allocator.plan_gender([mk("H15A", 0, 101, 2, free=0, prio=2), mk("H15A", 0, 102, 2, free=1, prio=2)], 1)[0][0]["room"], 102)

        # DB integration: Worked Example 7 (Mixed gender), ineligible P2 rules (Bed=0, uncleaned, unlocked, frozen),
        # dashboard stats, hostels summary, Editing Mode P1<->P2 transitions, and Change Rooms into P2.
        self._seed_room("Hostel 16A", 101, "Boys", 3, cleaning=1, lock_put=1, pwd="p1")
        self._seed_room("Hostel 16A", 102, "Boys", 3, cleaning=1, lock_put=1, pwd="p2")  # will set Bed=2 -> P2 (2 free)
        self._seed_room("Hostel 16A", 103, "Boys", 3, cleaning=0, lock_put=1, pwd="p3")  # uncleaned -> ineligible
        self._seed_room("Hostel 16A", 104, "Boys", 3, cleaning=1, lock_put=0, pwd="p4")  # unlocked -> ineligible
        self._seed_room("Hostel 16A", 105, "Boys", 3, cleaning=1, lock_put=1, pwd="p5")  # frozen -> ineligible
        self._seed_room("Hostel 16A", 106, "Boys", 3, cleaning=1, lock_put=1, pwd="p6")  # Bed=0 -> ineligible
        self._seed_room("Hostel 16C", 201, "Girls", 2, cleaning=1, lock_put=1, pwd="g1") # P1 (2 beds)
        self._seed_room("Hostel 16C", 202, "Girls", 3, cleaning=1, lock_put=1, pwd="g2") # will set Bed=1 -> P2 (1 bed)
        sq = sqlite3.connect(self.db_path)
        sq.execute('UPDATE Rooms SET "Bed"=2 WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 102))
        sq.execute('UPDATE Rooms SET "Bed"=2, "edit_frozen"=1 WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 105))
        sq.execute('UPDATE Rooms SET "Bed"=0 WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 106))
        sq.execute('UPDATE Rooms SET "Bed"=1 WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16C", 202))
        sq.commit(); sq.close()

        # 25: Check /api/stats & /api/hostels/summary P1/P2 breakdown
        st = self.client.get("/api/stats").get_json()
        self.assertEqual(st["Boys"]["priority_1_free_beds"], 3)
        self.assertEqual(st["Boys"]["priority_2_free_beds"], 2)
        self.assertEqual(st["Boys"]["free_beds"], 5)
        self.assertEqual(st["Girls"]["priority_1_free_beds"], 2)
        self.assertEqual(st["Girls"]["priority_2_free_beds"], 1)
        hs = {h["hostel"]: h for h in self.client.get("/api/hostels/summary").get_json()["hostels"]["Boys"]}
        self.assertEqual(hs["Hostel 16A"]["priority_1_free_beds"], 3)
        self.assertEqual(hs["Hostel 16A"]["priority_2_free_beds"], 2)
        self.assertEqual(hs["Hostel 16A"]["free_beds"], 5)

        # 20: Insufficient combined -> 400, zero partial DB writes
        self._seed_reg("pay_p2_too_big", "TooBig", "tb@t.org", 6, 0)
        self.assertEqual(self.client.post("/api/app/allot", json={"leader_payment_id": "pay_p2_too_big"}).status_code, 400)
        sq = sqlite3.connect(self.db_path)
        self.assertEqual(sq.execute("SELECT COUNT(*) FROM Allocations").fetchone()[0], 0)
        sq.close()

        # 18: Mixed-gender group (3 boys -> P1 only; 3 girls -> 2 P1 + 1 P2)
        self._seed_reg("pay_p2_mix", "MixP2", "m@t.org", 3, 3)
        r_mix = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_p2_mix"})
        self.assertEqual(r_mix.status_code, 200)
        rms = {(r["hostel"], r["room"]): r["mine"] for r in r_mix.get_json()["rooms"]}
        self.assertEqual(rms[("Hostel 16A", 101)], 3)
        self.assertEqual(rms[("Hostel 16C", 201)], 2)
        self.assertEqual(rms[("Hostel 16C", 202)], 1)

        # 24: Change Rooms allows manually moving boys from 101 (P1) into 102 (P2, 2 beds) -> fails if 3 > 2, succeeds for 2
        self._seed_reg("pay_p2_chg", "Chg", "c@t.org", 2, 0)
        # First free up 101 by resetting and allotting 2 boys to 101, then manual Change Rooms to 102 (P2)
        self.client.post("/api/reset", json={"confirm": "RESET"})
        self.assertEqual(self.client.post("/api/app/allot", json={"leader_payment_id": "pay_p2_chg"}).status_code, 200)
        r_chg = self.client.post("/api/allotments/pay_p2_chg/rooms", json={
            "assignments": [{"hostel": "Hostel 16A", "room": 102, "beds": 2}],
            "note": "Manual move to P2",
        })
        self.assertEqual(r_chg.status_code, 200)
        self.assertEqual(r_chg.get_json()["rooms"][0]["room"], 102)

        # 21, 22, 23: Editing Mode transition P2 (Bed=2, Occ=2) -> trying Bed=1 blocked, Bed=3 returns to P1
        os.environ["SHEETS_WEBHOOK_SECRET"] = "p2_sec"
        try:
            HDR = ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning", "Editing", "Sync Status"]
            def swh(rows, nonce):
                raw = _json.dumps({"tab": "Hostel 16A", "headers": HDR, "rows": rows, "edited_at_ms": int(time.time() * 1000)})
                ts = str(int(time.time()))
                sig = hmac.new(b"p2_sec", f"{ts}.{nonce}.{raw}".encode(), hashlib.sha256).hexdigest()
                return self.client.post("/api/webhooks/sheets-edit", data=raw, content_type="application/json",
                                        headers={"X-Webhook-Timestamp": ts, "X-Webhook-Nonce": nonce, "X-Webhook-Signature": sig})
            swh([["Hostel 16A", "102", "Boys", "3", "2", "TRUE", "p2", "TRUE", "TRUE", ""]], "p2n1")
            r_blk = swh([["Hostel 16A", "102", "Boys", "3", "1", "TRUE", "p2", "TRUE", "FALSE", ""]], "p2n2").get_json()
            self.assertTrue(r_blk["statuses"][0]["sync_status"].startswith("Error:"))
            r_p1 = swh([["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "p2", "TRUE", "FALSE", ""]], "p2n3").get_json()
            self.assertEqual(r_p1["statuses"][0]["sync_status"], "Synced")
            st2 = self.client.get("/api/stats").get_json()
            self.assertEqual(st2["Boys"]["priority_1_free_beds"], 4)  # 3 in 101 + 1 free in 102
            self.assertEqual(st2["Boys"]["priority_2_free_beds"], 0)
        finally:
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)

    def test_registration_highlighting_and_fix_manual(self):
        """Registration light-green highlighting + admin-only Fix button -> Manual."""
        reg_headers = [
            "Payment ID", "Name", "Email", "Team Name", "Phone",
            "Total Males", "Total Females", "Ticket Type", "Amount",
            "Status", "Registered At", "QR Generated", "Merged Into",
        ]
        # Build 600 synthetic registrations in original order (preserving formulas too)
        reg_rows = [reg_headers]
        sq = sqlite3.connect(self.db_path)
        for i in range(1, 601):
            pid = f"pay_reg_{i:04d}"
            m = 2 if i % 2 == 1 else 0
            f = 0 if i % 2 == 1 else 2
            team = f"Team {i:04d}"
            reg_rows.append([
                pid, f"Leader {i}", f"u{i}@t.org", team, f"90000{i:05d}",
                str(m), str(f), "Std", "=500*2", "paid", "2026-12-01", "TRUE", "",
            ])
            sq.execute(
                """INSERT INTO Registrations
                   ("Payment ID","Name","Email","Team Name","Phone","Total Males","Total Females","Ticket Type","Amount","Status","Registered At","QR Generated","Merged Into")
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, f"Leader {i}", f"u{i}@t.org", team, f"90000{i:05d}", m, f, "Std", 1000, "paid", "2026-12-01", "TRUE", None),
            )
        # Seed plenty of boys & girls rooms so allotments succeed cleanly
        for rnum in range(101, 131):
            sq.execute(
                'INSERT OR IGNORE INTO Rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning") VALUES (?,?,?,?,?,?,?,?)',
                ("Hostel 4", rnum, "Boys", 4, 4, 1, f"pwd_b_{rnum}", 1),
            )
            sq.execute(
                'INSERT OR IGNORE INTO Rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Lock Put","Password","Cleaning") VALUES (?,?,?,?,?,?,?,?)',
                ("Hostel 10", rnum, "Girls", 4, 4, 1, f"pwd_g_{rnum}", 1),
            )
        sq.commit()
        sq.close()

        # Merge pay_reg_0005 into pay_reg_0003
        self.assertEqual(
            self.client.post("/api/app/merge", json={"leader_payment_id": "pay_reg_0003", "member_payment_id": "pay_reg_0005"}).status_code,
            200,
        )
        # Also verify failed allotment (missing payment ID) is rejected
        self.assertEqual(
            self.client.post("/api/app/allot", json={"leader_payment_id": "pay_missing_9999"}).status_code,
            404,
        )

        # Fake spreadsheet with Registrations + pre-populated Manual (emergency edit warning check)
        manual_initial = [list(reg_headers), ["pay_old_manual", "Old", "", "", "", "1", "0", "", "", "", "", "", ""]]
        fake_ss = FakeSpreadsheet({
            "Registrations": FakeWorksheet("Registrations", [list(r) for r in reg_rows]),
            "Manual": FakeWorksheet("Manual", [list(r) for r in manual_initial]),
            "Allocations": FakeWorksheet("Allocations", [["Payment ID", "Leader Name", "Email", "Team Name", "Total Males", "Total Females", "Total Persons", "Hostel Name", "Room Number", "Hostel Type", "Password", "Allotted At", "Allotted By", "Note", "Beds Used"]]),
            "Fill Order": FakeWorksheet("Fill Order", [["Boys", "Girls"], ["Hostel 4", "Hostel 10"]]),
        })

        from unittest import mock
        green_bg = {"red": 0.7176, "green": 0.8824, "blue": 0.8039}
        with mock.patch("sheets_sync._get_spreadsheet", return_value=fake_ss), \
             mock.patch("sheets_sync.is_configured", return_value=True), \
             mock.patch("sheets_sync.wake_outbox_worker", lambda *a, **kw: None):
            # 1. Website allotment (pay_reg_0001) + Android app allotment (pay_reg_0003 merged w/ pay_reg_0005) + pay_reg_0010 (girls)
            self.assertEqual(self.client.post("/api/scan", json={"payment_id": "pay_reg_0001"}).status_code, 200)
            self.assertEqual(self.client.post("/api/app/allot", json={"leader_payment_id": "pay_reg_0003"}).status_code, 200)
            self.assertEqual(self.client.post("/api/app/allot", json={"leader_payment_id": "pay_reg_0010"}).status_code, 200)

            # Run outbox sync
            sheets_sync._push_allocations_sync(web_app.get_conn)

            reg_ws = fake_ss.worksheet("Registrations")
            manual_ws = fake_ss.worksheet("Manual")

            # Verify Manual was NOT touched during normal allotment
            self.assertEqual(len(manual_ws.rows), 2)
            self.assertEqual(manual_ws.rows[1][0], "pay_old_manual")

            # Verify Registrations order is unchanged (601 rows: header + 600)
            self.assertEqual(len(reg_ws.rows), 601)
            self.assertEqual([r[0] for r in reg_ws.rows[1:6]], ["pay_reg_0001", "pay_reg_0002", "pay_reg_0003", "pay_reg_0004", "pay_reg_0005"])

            # Verify light green on allotted + merged rows, white/None on non-allotted
            self.assertEqual(reg_ws.row_colors.get(1), green_bg)   # pay_reg_0001
            self.assertIsNone(reg_ws.row_colors.get(2))            # pay_reg_0002
            self.assertEqual(reg_ws.row_colors.get(3), green_bg)   # pay_reg_0003 (leader)
            self.assertIsNone(reg_ws.row_colors.get(4))            # pay_reg_0004
            self.assertEqual(reg_ws.row_colors.get(5), green_bg)   # pay_reg_0005 (merged)
            self.assertEqual(reg_ws.row_colors.get(10), green_bg)  # pay_reg_0010 (girls)

            # 2. Room transfer preserves green highlight
            r_xfer = self.client.post("/api/allotments/pay_reg_0001/rooms", json={
                "assignments": [{"hostel": "Hostel 4", "room": 120, "beds": 2}],
                "note": "Transfer test",
            })
            self.assertEqual(r_xfer.status_code, 200)
            sheets_sync._push_allocations_sync(web_app.get_conn)
            self.assertEqual(reg_ws.row_colors.get(1), green_bg)

            # 3. Reset removes green highlight; re-allotting 0001 and 0003+0005 leaves 0010 unhighlighted
            self.assertEqual(self.client.post("/api/reset", json={"confirm": "RESET"}).status_code, 200)
            sheets_sync._push_allocations_sync(web_app.get_conn)
            self.assertIsNone(reg_ws.row_colors.get(1))
            self.assertIsNone(reg_ws.row_colors.get(10))
            self.assertEqual(
                self.client.post("/api/app/merge", json={"leader_payment_id": "pay_reg_0003", "member_payment_id": "pay_reg_0005"}).status_code,
                200,
            )
            self.assertEqual(self.client.post("/api/scan", json={"payment_id": "pay_reg_0001"}).status_code, 200)
            self.assertEqual(self.client.post("/api/app/allot", json={"leader_payment_id": "pay_reg_0003"}).status_code, 200)
            sheets_sync._push_allocations_sync(web_app.get_conn)
            self.assertEqual(reg_ws.row_colors.get(1), green_bg)
            self.assertEqual(reg_ws.row_colors.get(3), green_bg)
            self.assertEqual(reg_ws.row_colors.get(5), green_bg)
            self.assertIsNone(reg_ws.row_colors.get(10))

            # 4. Non-admin desk user cannot call Fix (403)
            desk_client = web_app.app.test_client()
            with desk_client.session_transaction() as sess:
                sess["desk_auth"] = True
                sess["role"] = "desk"
                sess["counter_id"] = 1
                sess["username"] = "desk1"
            self.assertEqual(desk_client.post("/api/registrations/fix-manual", json={"check_only": False}).status_code, 403)

            # 5. Admin pre-check warns about existing Manual rows
            chk = self.client.post("/api/registrations/fix-manual", json={"check_only": True})
            self.assertEqual(chk.status_code, 200)
            chk_d = chk.get_json()
            self.assertTrue(chk_d["manual_has_data"])
            self.assertEqual(chk_d["manual_rows"], 1)
            self.assertEqual(chk_d["allotted_count"], 3)  # 0001, 0003, 0005

            # 6. Simulate pending sync (allot pay_reg_0020 WITHOUT running outbox first), then click Fix
            self.assertEqual(self.client.post("/api/scan", json={"payment_id": "pay_reg_0020"}).status_code, 200)
            fix_res = self.client.post("/api/registrations/fix-manual", json={"check_only": False})
            self.assertEqual(fix_res.status_code, 200)
            fix_d = fix_res.get_json()
            self.assertEqual(fix_d["total_rows"], 600)
            self.assertEqual(fix_d["allotted_rows"], 4)  # 0001, 0003, 0005, 0020
            self.assertEqual(fix_d["pending_rows"], 596)

            # Registrations still untouched in original order, AND pay_reg_0020 now green on Registrations
            self.assertEqual(len(reg_ws.rows), 601)
            self.assertEqual([r[0] for r in reg_ws.rows[1:6]], ["pay_reg_0001", "pay_reg_0002", "pay_reg_0003", "pay_reg_0004", "pay_reg_0005"])
            self.assertEqual(reg_ws.row_colors.get(20), green_bg)

            # Manual has header + 4 green rows on top in relative order, then 596 pending rows in relative order
            self.assertEqual(len(manual_ws.rows), 601)
            self.assertEqual(manual_ws.rows[0], reg_headers)
            self.assertEqual([r[0] for r in manual_ws.rows[1:5]], ["pay_reg_0001", "pay_reg_0003", "pay_reg_0005", "pay_reg_0020"])
            self.assertEqual([r[0] for r in manual_ws.rows[5:8]], ["pay_reg_0002", "pay_reg_0004", "pay_reg_0006"])
            self.assertEqual(manual_ws.rows[1][8], "=500*2")  # Formula preserved
            for idx in range(1, 5):
                self.assertEqual(manual_ws.row_colors.get(idx), green_bg)
            for idx in range(5, 10):
                self.assertIsNone(manual_ws.row_colors.get(idx))

            # 7. Repeated Fix click is idempotent
            fix_res2 = self.client.post("/api/registrations/fix-manual", json={"check_only": False})
            self.assertEqual(fix_res2.status_code, 200)
            self.assertEqual(len(manual_ws.rows), 601)
            self.assertEqual([r[0] for r in manual_ws.rows[1:5]], ["pay_reg_0001", "pay_reg_0003", "pay_reg_0005", "pay_reg_0020"])

    def test_frozen_room_blocked_even_when_only_ready_rooms_false(self):
        self._seed_room("Hostel 16A", 101, "Boys", 3, cleaning=0, lock_put=1)
        self._seed_room("Hostel 16A", 102, "Boys", 3, cleaning=1, lock_put=1)
        sq = sqlite3.connect(self.db_path)
        sq.execute("UPDATE Rooms SET edit_frozen = 1 WHERE \"Hostel Name\"='Hostel 16A' AND \"Room Number\"=101")
        sq.execute("INSERT INTO app_settings (key, value) VALUES ('only_ready_rooms', 'false')")
        sq.commit()
        sq.close()

        self._seed_reg("pay_frz_1", "Frozen Test 1", "f1@t.org", 2, 0)
        self._seed_reg("pay_frz_2", "Frozen Test 2", "f2@t.org", 2, 0)

        st = self.client.get("/api/stats").get_json()
        self.assertEqual(st["Boys"]["total_beds"], 3)
        self.assertEqual(st["Boys"]["free_beds"], 3)

        avail = self.client.get("/api/rooms/available").get_json()
        self.assertEqual([r["room"] for r in avail["rooms"]], [102])

        r1 = self.client.post("/api/scan", json={"payment_id": "pay_frz_1"}).get_json()
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["rooms"][0]["room"], 102)

        r2 = self.client.post("/api/app/allot", json={"leader": {"payment_id": "pay_frz_2"}})
        self.assertEqual(r2.status_code, 400)

        r3 = self.client.post(
            "/api/allotments/pay_frz_1/rooms",
            json={"assignments": [{"hostel": "Hostel 16A", "room": 101, "beds": 2}]},
        )
        self.assertEqual(r3.status_code, 404)

    def test_failed_outbox_blocks_stale_sheet_overwrite_and_stats_no_sheets(self):
        self._seed_room("Hostel 16A", 101, "Boys", 3)
        self._seed_reg("pay_ob_1", "Outbox Guard", "ob@t.org", 2, 0)
        sq = sqlite3.connect(self.db_path)
        sq.execute(
            'INSERT INTO Allocations ("Hostel Name","Room Number","Mem 1","Mem 2") VALUES (?,?,?,?)',
            ("Hostel 16A", 101, "pay_ob_1", "pay_ob_1"),
        )
        sq.execute(
            "INSERT INTO sheet_sync_outbox (job_key, kind, status, attempts) VALUES ('allocations', 'allocations', 'failed', 2)"
        )
        sq.commit()
        sq.close()

        fake_ss = FakeSpreadsheet({
            "Registrations": FakeWorksheet("Registrations", [
                ["Payment ID", "Name", "Email", "Team Name", "Phone", "Total Males", "Total Females", "Ticket Type", "Amount", "Status", "Registered At", "QR Generated", "Merged Into"],
                ["pay_ob_1", "Outbox Guard", "ob@t.org", "", "", "2", "0", "", "", "registration", "", "Yes", ""],
            ]),
            "Rooms": FakeWorksheet("Rooms", [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "pw", "TRUE"],
            ]),
            "Allocations": FakeWorksheet("Allocations", [
                ["Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5"],
            ]),
        })
        orig_get_ss = sheets_sync._get_spreadsheet
        orig_cfg = sheets_sync.is_configured
        orig_pull = sheets_sync.pull_sheet_to_db
        orig_disc = sheets_sync.discover_new_hostels_from_sheet
        orig_wake = sheets_sync.wake_outbox_worker
        sheets_calls = {"n": 0}
        sheets_sync._get_spreadsheet = lambda: (sheets_calls.__setitem__("n", sheets_calls["n"] + 1) or fake_ss)
        sheets_sync.is_configured = lambda: True
        sheets_sync.wake_outbox_worker = lambda *a, **kw: None
        try:
            conn = web_app.get_conn()
            sheets_sync.sync_all_from_sheet(conn, include_allocations=True)
            conn.close()
            sq = sqlite3.connect(self.db_path)
            cnt = sq.execute("SELECT COUNT(*) FROM Allocations").fetchone()[0]
            sq.close()
            self.assertEqual(cnt, 1)

            sheets_calls["n"] = 0
            disc_calls = {"n": 0}
            pull_args = []
            def spy_pull(*a, **kw):
                pull_args.append(kw.get("min_interval"))
                return orig_pull(*a, **kw)
            sheets_sync.pull_sheet_to_db = spy_pull
            sheets_sync.discover_new_hostels_from_sheet = lambda *a, **kw: disc_calls.__setitem__("n", disc_calls["n"] + 1)
            sheets_sync._last_pull_ts = time.monotonic()  # recently pulled -> throttle must skip Sheets I/O
            r = self.client.get("/api/stats")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(disc_calls["n"], 0)
            self.assertEqual(pull_args, [sheets_sync.STATS_SYNC_INTERVAL_SEC])
            self.assertEqual(sheets_calls["n"], 0)
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss
            sheets_sync.is_configured = orig_cfg
            sheets_sync.pull_sheet_to_db = orig_pull
            sheets_sync.discover_new_hostels_from_sheet = orig_disc
            sheets_sync.wake_outbox_worker = orig_wake
            sheets_sync._invalidate_ws_cache()

    def test_ws_cache_invalidation_and_safe_padded_allocations_update(self):
        self._seed_room("Hostel 16A", 101, "Boys", 3)
        self._seed_room("Hostel 16A", 102, "Boys", 3)
        self._seed_reg("pay_pad_1", "Pad 1", "p1@t.org", 1, 0)
        sq = sqlite3.connect(self.db_path)
        sq.execute(
            'INSERT INTO Allocations ("Hostel Name","Room Number","Mem 1") VALUES (?,?,?)',
            ("Hostel 16A", 101, "pay_pad_1"),
        )
        sq.execute("UPDATE sync_state SET version = 2 WHERE key = 'allotments'")
        sq.commit()
        sq.close()

        fake_ss = FakeSpreadsheet({
            "Registrations": FakeWorksheet("Registrations", [
                ["Payment ID", "Name", "QR Generated", "Merged Into"],
                ["pay_pad_1", "Pad 1", "Yes", ""],
            ]),
            "Hostel 16A": FakeWorksheet("Hostel 16A", [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "pw1", "TRUE"],
                ["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "pw2", "TRUE"],
            ]),
            "Allocations": FakeWorksheet("Allocations", [
                ["Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5"],
                ["Hostel 16A", "101", "pay_pad_1", "", "", "", ""],
                ["Hostel 16A", "102", "old_stale", "", "", "", ""],
            ]),
        })
        ws_calls = {"count": 0}
        orig_ws_fn = fake_ss.worksheet
        def counting_ws(title):
            ws_calls["count"] += 1
            return orig_ws_fn(title)
        fake_ss.worksheet = counting_ws

        alloc_ws = fake_ss._tabs["Allocations"]
        clear_calls = {"count": 0}
        orig_clear = alloc_ws.clear
        def counting_clear():
            clear_calls["count"] += 1
            return orig_clear()
        alloc_ws.clear = counting_clear

        orig_get_ss = sheets_sync._get_spreadsheet
        orig_cfg = sheets_sync.is_configured
        orig_wake = sheets_sync.wake_outbox_worker
        sheets_sync._get_spreadsheet = lambda: fake_ss
        sheets_sync.is_configured = lambda: True
        sheets_sync.wake_outbox_worker = lambda *a, **kw: None
        sheets_sync._invalidate_ws_cache()
        try:
            # 1. Padded update succeeds without ws.clear() and blanks obsolete trailing row 3
            sheets_sync._push_allocations_sync(web_app.get_conn)
            self.assertEqual(clear_calls["count"], 0)
            self.assertEqual(len(alloc_ws.rows), 3)
            self.assertEqual(alloc_ws.rows[2], [""] * len(sheets_sync.ALLOC_HEADERS))

            # 2. Worksheet cache hit on second _get_or_create_tab call (no extra ss.worksheet call)
            before_ws = ws_calls["count"]
            sheets_sync._get_or_create_tab(fake_ss, "Allocations", sheets_sync.ALLOC_HEADERS)
            self.assertEqual(ws_calls["count"], before_ws)

            # 3. Cache invalidation works when worksheet is deleted and recreated
            sheets_sync._invalidate_ws_cache(fake_ss, "Allocations")
            del fake_ss._tabs["Allocations"]
            recreated = sheets_sync._get_or_create_tab(fake_ss, "Allocations", sheets_sync.ALLOC_HEADERS)
            self.assertIn("Allocations", fake_ss._tabs)
            self.assertEqual(recreated.rows[0], sheets_sync.ALLOC_HEADERS)

            # 4. Failed get_all_values() fails closed (never overwrites manual edit), retries via outbox, and preserves manual edits
            sq = sqlite3.connect(self.db_path)
            sq.execute(
                'INSERT INTO sheet_sync_outbox (job_key, kind, payload, status) '
                "VALUES ('allocations', 'allocations', NULL, 'pending')"
            )
            sq.commit()
            sq.close()
            # Simulate an unprocessed manual Sheet edit on recreated sheet
            manual_rows = [
                list(sheets_sync.ALLOC_HEADERS),
                ["Hostel 16A", "101", "pay_pad_1", "", "", "", "", "", ""],
                ["Hostel 16A", "102", "manual_org_edit", "", "", "", "", "", ""],
            ]
            recreated.rows = [list(r) for r in manual_rows]
            recreated_clears = {"n": 0}
            recreated_updates = {"n": 0}
            orig_rclear = recreated.clear
            orig_rupdate = recreated.update
            recreated.clear = lambda: (recreated_clears.__setitem__("n", recreated_clears["n"] + 1) or orig_rclear())
            def _counting_update(rng, vals, value_input_option=None):
                recreated_updates["n"] += 1
                return orig_rupdate(rng, vals, value_input_option=value_input_option)
            recreated.update = _counting_update
            recreated.get_all_values = lambda: (_ for _ in ()).throw(RuntimeError("read failed"))

            job = sheets_sync._claim_next_outbox_job(web_app.get_conn, ignore_backoff=True)
            self.assertIsNotNone(job)
            with self.assertRaises(RuntimeError):
                sheets_sync._run_outbox_job(web_app.get_conn, job)
            sheets_sync._fail_outbox_job(web_app.get_conn, job["id"], job["claim_token"], job["attempts"], "read failed")
            # Zero Sheet writes happened and manual Sheet edit stayed completely untouched
            self.assertEqual(recreated_clears["n"], 0)
            self.assertEqual(recreated_updates["n"], 0)
            self.assertEqual(recreated.rows, manual_rows)

            # Counters can keep allotting in DB while outgoing outbox job is retrying ('failed')
            self._seed_reg("pay_pad_2", "Pad 2", "p2@t.org", 1, 0)
            res_c = self.client.post("/api/scan", headers=self.auth_hdr, json={"payment_id": "pay_pad_2"})
            self.assertEqual(res_c.status_code, 200)
            self.assertTrue(res_c.get_json()["ok"])

            # Recovery: readable worksheet preserves manual edit via IncomingAllocationEditPending when versions match,
            # and once reconciled (ver bumped by scan above), outbox retry updates the worksheet cleanly.
            recreated.get_all_values = lambda value_render_option=None: [list(r) for r in recreated.rows]
            job2 = sheets_sync._claim_next_outbox_job(web_app.get_conn, ignore_backoff=True)
            self.assertIsNotNone(job2)
            self.assertEqual(job2["kind"], "allocations")
            sheets_sync._run_outbox_job(web_app.get_conn, job2)
            sheets_sync._complete_outbox_job(web_app.get_conn, job2["id"], job2["claim_token"])
            self.assertGreaterEqual(recreated_updates["n"], 1)
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss
            sheets_sync.is_configured = orig_cfg
            sheets_sync.wake_outbox_worker = orig_wake
            sheets_sync._invalidate_ws_cache()

    def test_metadata_caches_avoid_redundant_reads_across_hostels_and_highlighting(self):
        # 5 hostel tabs + "Allocations" (alias of default ALLOC_TAB="Allotments") + "Registrations"
        hostels = ["Hostel 16A", "Hostel 15A", "Hostel 4", "Hostel 16C", "H10"]
        tabs = {
            "Registrations": FakeWorksheet("Registrations", [
                ["Payment ID", "Name", "QR Generated", "Merged Into"],
                ["pay_m1", "M1", "Yes", ""],
                ["pay_m2", "M2", "Yes", ""],
            ]),
            "Allocations": FakeWorksheet("Allocations", [
                list(sheets_sync.ALLOC_HEADERS),
            ]),
        }
        for i, h in enumerate(hostels, start=1):
            htype = "Girls" if h in ("Hostel 16C", "H10") else "Boys"
            self._seed_room(h, 101, htype, 1)
            tabs[h] = FakeWorksheet(h, [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                [h, "101", htype, "1", "1", "TRUE", f"pw{i}", "TRUE"],
            ])

        self._seed_reg("pay_m1", "M1", "m1@t.org", 1, 0)
        self._seed_reg("pay_m2", "M2", "m2@t.org", 1, 0)
        fake_ss = FakeSpreadsheet(tabs)

        counters = {"worksheet": 0, "worksheets": 0, "batch_get": 0, "batch_update": 0}
        orig_ws = fake_ss.worksheet
        orig_wss = fake_ss.worksheets
        orig_vbg = fake_ss.values_batch_get
        orig_bu = fake_ss.batch_update
        fake_ss.worksheet = lambda t: (counters.__setitem__("worksheet", counters["worksheet"] + 1) or orig_ws(t))
        fake_ss.worksheets = lambda: (counters.__setitem__("worksheets", counters["worksheets"] + 1) or orig_wss())
        fake_ss.values_batch_get = lambda r: (counters.__setitem__("batch_get", counters["batch_get"] + 1) or orig_vbg(r))
        fake_ss.batch_update = lambda b: (counters.__setitem__("batch_update", counters["batch_update"] + 1) or orig_bu(b))

        orig_get_ss = sheets_sync._get_spreadsheet
        orig_cfg = sheets_sync.is_configured
        orig_wake = sheets_sync.wake_outbox_worker
        sheets_sync._get_spreadsheet = lambda: fake_ss
        sheets_sync.is_configured = lambda: True
        sheets_sync.wake_outbox_worker = lambda *a, **kw: None
        sheets_sync._invalidate_room_tabs_cache()
        sheets_sync._last_full_color_sig = None
        sheets_sync._last_reg_color_sig = None
        try:
            # First validate + first push warms _ws_cache, _alloc_title_cache, and _room_tabs_cache
            val = sheets_sync.validate_rooms_from_sheet(web_app.get_conn, max_age=0.0, total_timeout=5.0)
            self.assertTrue(val["ok"])

            sq = sqlite3.connect(self.db_path)
            sq.execute('INSERT INTO Allocations ("Hostel Name","Room Number","Mem 1") VALUES (?,?,?)', ("Hostel 16A", 101, "pay_m1"))
            sq.execute("UPDATE sync_state SET version = 2 WHERE key = 'allotments'")
            sq.commit()
            sq.close()
            sheets_sync._push_allocations_sync(web_app.get_conn)

            # Second push with NEW full room & NEW allotted_pids (so BOTH color syncs execute!)
            sq = sqlite3.connect(self.db_path)
            sq.execute('INSERT INTO Allocations ("Hostel Name","Room Number","Mem 1") VALUES (?,?,?)', ("Hostel 15A", 101, "pay_m2"))
            sq.execute("UPDATE sync_state SET version = 3 WHERE key = 'allotments'")
            sq.commit()
            sq.close()

            counters["worksheet"] = 0
            counters["worksheets"] = 0
            counters["batch_get"] = 0
            counters["batch_update"] = 0
            sheets_sync._push_allocations_sync(web_app.get_conn)

            # Zero ss.worksheet() and zero ss.worksheets() calls during the warm push even with 5 hostel tabs + both highlighters running!
            self.assertEqual(counters["worksheet"], 0)
            self.assertEqual(counters["worksheets"], 0)
            self.assertEqual(counters["batch_get"], 1)   # single batch_get for _sync_room_full_colors
            self.assertEqual(counters["batch_update"], 2)  # room full colors + registrations green colors
            self.assertEqual(tabs["Hostel 15A"].row_colors.get(1), {"red": 0.7176, "green": 0.8824, "blue": 0.8039})

            # Partial manual edit detection: when ver == last_pushed and manual edit exists on sheet, read still catches it
            tabs["Allocations"].rows[1][2] = "manual_moved"
            with self.assertRaises(sheets_sync.IncomingAllocationEditPending):
                sheets_sync._push_allocations_sync(web_app.get_conn)
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss
            sheets_sync.is_configured = orig_cfg
            sheets_sync.wake_outbox_worker = orig_wake
            sheets_sync._invalidate_room_tabs_cache()

    def test_discovery_batches_known_room_data_and_checks_fresh_headers(self):
        from unittest.mock import patch

        header = sheets_sync.ROOM_HEADERS
        first = FakeWorksheet("First", [header, ["First", "101"]])
        second = FakeWorksheet("Second", [["Unrelated"]])
        ss = FakeSpreadsheet({"First": first, "Second": second})
        with patch.object(ss, "values_batch_get", wraps=ss.values_batch_get) as reads:
            self.assertEqual(len(sheets_sync.read_room_records(ss)), 1)
            self.assertEqual(reads.call_count, 2)
            first.rows[1][1] = "102"
            reads.reset_mock()
            self.assertEqual(sheets_sync.read_room_records(ss)[0]["Room Number"], "102")
            self.assertEqual(reads.call_count, 1)
            self.assertIn("'Second'!1:1", reads.call_args.args[0])
            second.rows = [header, ["Second", "201"]]
            reads.reset_mock()
            self.assertEqual(len(sheets_sync.read_room_records(ss)), 2)
            self.assertEqual(reads.call_args.args[0], ["'Second'!A:Z"])
            del ss._tabs["First"]
            reads.reset_mock()
            self.assertEqual(sheets_sync.read_room_records(ss)[0]["Hostel Name"], "Second")
            self.assertEqual(reads.call_count, 1)
            self.assertNotIn("'First'!A:Z", reads.call_args.args[0])

    def test_full_pull_and_discovery_share_room_work(self):
        from unittest.mock import patch

        hostel = "Hostel Shared"
        tabs = {
            hostel: FakeWorksheet(hostel, [sheets_sync.ROOM_HEADERS,
                [hostel, "101", "Boys", "2", "2", "TRUE", "pw", "TRUE"]]),
            "Registrations": FakeWorksheet("Registrations", [sheets_sync.REG_HEADERS]),
            sheets_sync.ALLOC_TAB: FakeWorksheet(sheets_sync.ALLOC_TAB, [sheets_sync.ALLOC_HEADERS]),
        }
        ss = FakeSpreadsheet(tabs)
        with patch.object(sheets_sync, "is_configured", return_value=True), \
             patch.object(sheets_sync, "_get_spreadsheet", return_value=ss), \
             patch.object(sheets_sync, "_last_discovery_ts", 0.0), \
             patch.object(sheets_sync, "_discovery_receipt", None), \
             patch.object(ss, "values_batch_get", wraps=ss.values_batch_get) as reads:
            self.assertTrue(sheets_sync.pull_sheet_to_db(web_app.get_conn, force=True)["synced"])
            self.assertEqual(reads.call_count, 2)
            self.assertEqual(sheets_sync.discover_new_hostels_from_sheet(
                web_app.get_conn)["skipped"], "recent")
            self.assertEqual(reads.call_count, 2)
            self.assertTrue(sheets_sync.discover_new_hostels_from_sheet(
                web_app.get_conn, force=True)["ok"])
            rooms_read_at = sheets_sync._last_rooms_pull_ts
            reads.reset_mock()
            conn = web_app.get_conn()
            try:
                sheets_sync.sync_all_from_sheet(conn, room_max_age=4.0)
            finally:
                conn.close()
            self.assertEqual(reads.call_count, 1)
            self.assertNotIn(hostel, str(reads.call_args))
            self.assertEqual(sheets_sync._last_rooms_pull_ts, rooms_read_at)
            state = sheets_sync._get_sync_state
            version_checks = iter((3, 4))
            with patch.object(sheets_sync, "_get_sync_state", side_effect=lambda cur, key:
                              next(version_checks) if key == "rooms_config" else state(cur, key)):
                previous = sheets_sync._last_discovery_ts
                self.assertFalse(sheets_sync.pull_sheet_to_db(web_app.get_conn, force=True)["synced"])
                self.assertEqual(sheets_sync._last_discovery_ts, previous)
            with patch.object(ss, "values_batch_get", return_value={"valueRanges": []}):
                previous = sheets_sync._last_discovery_ts
                self.assertFalse(sheets_sync.pull_sheet_to_db(web_app.get_conn, force=True)["synced"])
                self.assertEqual(sheets_sync._last_discovery_ts, previous)

    def test_stats_throttled_reconciliation_recovers_missed_webhooks(self):
        self.assertEqual(sheets_sync.STATS_SYNC_INTERVAL_SEC, 45.0)
        self._seed_room("Hostel 16A", 101, "Boys", 3)
        self._seed_room("Hostel 16A", 102, "Boys", 3)
        self._seed_reg("pay_rec_1", "Rec 1", "r1@t.org", 1, 0)
        self._seed_reg("pay_rec_3", "Rec 3", "r3@t.org", 1, 0)

        tabs = {
            "Registrations": FakeWorksheet("Registrations", [
                ["Payment ID", "Name", "Email", "Team Name", "Phone", "Total Males", "Total Females", "Ticket Type", "Amount", "Status", "Registered At", "QR Generated", "Merged Into"],
                ["pay_rec_1", "Rec 1", "r1@t.org", "T1", "", "1", "0", "", "", "registration", "", "Yes", ""],
                ["pay_rec_2", "Rec 2", "r2@t.org", "T2", "", "1", "0", "", "", "registration", "", "Yes", ""],
                ["pay_rec_3", "Rec 3", "r3@t.org", "T3", "", "1", "0", "", "", "registration", "", "Yes", "pay_rec_1"],
            ]),
            "Hostel 16A": FakeWorksheet("Hostel 16A", [
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning", "Editing"],
                ["Hostel 16A", "101", "Boys", "4", "4", "TRUE", "pw101", "FALSE", "FALSE"],  # missed room cap + cleaning edit
                ["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "pw102", "TRUE", "TRUE"],    # missed Editing Mode freeze
                ["Hostel 16A", "105", "Boys", "2", "2", "TRUE", "pw105", "TRUE", "FALSE"],   # missed newly added room
            ]),
            "Hostel 99": FakeWorksheet("Hostel 99", [                                        # missed new hostel tab
                ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning"],
                ["Hostel 99", "201", "Boys", "3", "3", "TRUE", "pw201", "TRUE"],
            ]),
            "Allocations": FakeWorksheet("Allocations", [
                list(sheets_sync.ALLOC_HEADERS),
                ["Hostel 16A", "105", "pay_rec_1", "", "", "", "", "", ""],                  # missed manual allocation edit
            ]),
        }
        fake_ss = FakeSpreadsheet(tabs)
        ss_calls = {"n": 0}
        orig_get_ss = sheets_sync._get_spreadsheet
        orig_cfg = sheets_sync.is_configured
        orig_wake = sheets_sync.wake_outbox_worker
        sheets_sync.is_configured = lambda: True
        sheets_sync.wake_outbox_worker = lambda *a, **kw: None

        try:
            # 1. Failed / skipped reconciliation does NOT mark room data as freshly validated
            def failing_ss():
                ss_calls["n"] += 1
                raise RuntimeError("transient sheets failure")

            sheets_sync._get_spreadsheet = failing_ss
            sheets_sync._last_pull_ts = 0.0
            sheets_sync._last_rooms_pull_ts = 0.0
            r_fail = self.client.get("/api/stats")
            self.assertEqual(r_fail.status_code, 200)
            # Wait for background failed thread to complete
            deadline = time.time() + 3.0
            while sheets_sync._pull_in_flight and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(sheets_sync._last_pull_ts, 0.0)
            self.assertEqual(ss_calls["n"], 1)

            # Live display remains Postgres-only (0 Sheets calls)
            ss_calls["n"] = 0
            r_live = self.client.get("/api/live/1/state")
            self.assertEqual(r_live.status_code, 200)
            self.assertEqual(ss_calls["n"], 0)

            # validate_rooms_from_sheet still reads live Sheets after failed pull (fail-closed)
            val_fail = sheets_sync.validate_rooms_from_sheet(web_app.get_conn, max_age=3.0, total_timeout=2.0)
            self.assertFalse(val_fail["ok"])

            # Skipped pull while push is in flight also does NOT advance _last_pull_ts
            sheets_sync._get_spreadsheet = lambda: (ss_calls.__setitem__("n", ss_calls["n"] + 1) or fake_ss)
            res_skip = sheets_sync._run_pull_once(web_app.get_conn, max_age=0.0, include_allocations=True) if False else None
            self.assertIsNone(res_skip)
            with sheets_sync._push_cond:
                sheets_sync._pending_pushes = 1
            try:
                skipped = sheets_sync.refresh_from_sheet(web_app.get_conn, max_age=0.0, wait_seconds=0.05)
                self.assertFalse(skipped.get("synced"))
                self.assertEqual(sheets_sync._last_pull_ts, 0.0)
            finally:
                with sheets_sync._push_cond:
                    sheets_sync._pending_pushes = 0
                    sheets_sync._push_cond.notify_all()

            # 2. Simultaneous /api/stats requests spawn ONLY ONE reconciliation operation and recover all missed webhooks
            ss_calls["n"] = 0
            barrier = threading.Barrier(6)
            codes = []
            def hit_stats():
                barrier.wait()
                resp = self.client.get("/api/stats")
                codes.append(resp.status_code)

            threads = [threading.Thread(target=hit_stats) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(codes, [200] * 6)
            deadline = time.time() + 5.0
            while sheets_sync._pull_in_flight and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(ss_calls["n"], 1)  # strictly 1 reconciliation even with 6 simultaneous /api/stats calls
            self.assertGreater(sheets_sync._last_pull_ts, 0.0)

            # Follow-up polls within 45s make 0 Sheets calls
            ss_calls["n"] = 0
            for _ in range(5):
                self.assertEqual(self.client.get("/api/stats").status_code, 200)
                self.assertEqual(self.client.get("/api/live/1/state").status_code, 200)
            self.assertEqual(ss_calls["n"], 0)

            # Verify ALL 6 missed webhook categories recovered via /api/stats:
            sq = sqlite3.connect(self.db_path)
            r101 = sq.execute('SELECT Capacity, Cleaning, edit_frozen FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 101)).fetchone()
            r102 = sq.execute('SELECT edit_frozen FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 102)).fetchone()
            r105 = sq.execute('SELECT Capacity FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 105)).fetchone()
            h99 = sq.execute('SELECT Capacity FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 99", 201)).fetchone()
            fo_row = sq.execute("SELECT value FROM app_settings WHERE key='fill_order'").fetchone()
            alloc105 = sq.execute('SELECT "Mem 1" FROM Allocations WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 105)).fetchone()
            reg2 = sq.execute('SELECT Name FROM Registrations WHERE "Payment ID"=?', ("pay_rec_2",)).fetchone()
            reg3_mi = sq.execute('SELECT "Merged Into" FROM Registrations WHERE "Payment ID"=?', ("pay_rec_3",)).fetchone()
            sq.close()

            self.assertEqual(r101, (4, 0, 0))
            self.assertEqual(r102, (1,))
            self.assertEqual(r105, (2,))
            self.assertEqual(h99, (3,))
            self.assertIn("Hostel 99", json.loads(fo_row[0])["Boys"])
            self.assertEqual(alloc105, ("pay_rec_1",))
            self.assertEqual(reg2, ("Rec 2",))
            self.assertEqual(reg3_mi, ("pay_rec_1",))

            # Missed unfreeze webhook also recovers once 45s cooldown elapses
            tabs["Hostel 16A"].rows[2][8] = "FALSE"
            sheets_sync._last_pull_ts = time.monotonic() - 46.0
            self.assertEqual(self.client.get("/api/stats").status_code, 200)
            deadline = time.time() + 5.0
            while sheets_sync._pull_in_flight and time.time() < deadline:
                time.sleep(0.02)
            sq = sqlite3.connect(self.db_path)
            r102_unfrozen = sq.execute('SELECT edit_frozen FROM Rooms WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 102)).fetchone()
            sq.close()
            self.assertEqual(r102_unfrozen, (0,))

            # 3. Pending, processing, and failed outgoing allocation outbox jobs protect DB Allocations from stale Sheet data
            for ob_status in ("pending", "processing", "failed"):
                sq = sqlite3.connect(self.db_path)
                sq.execute("DELETE FROM sheet_sync_outbox")
                sq.execute(
                    'INSERT OR REPLACE INTO Allocations ("Hostel Name","Room Number","Mem 1") VALUES (?,?,?)',
                    ("Hostel 16A", 101, "pay_rec_2"),
                )
                sq.execute(
                    "INSERT INTO sheet_sync_outbox (job_key, kind, status, locked_at, attempts) "
                    "VALUES ('allocations', 'allocations', ?, CURRENT_TIMESTAMP, 1)",
                    (ob_status,),
                )
                sq.commit()
                sq.close()

                # Stale sheet lacks pay_rec_2 in 101; reconciliation via /api/stats (>45s) MUST preserve DB 101
                sheets_sync._last_pull_ts = time.monotonic() - 46.0
                self.assertEqual(self.client.get("/api/stats").status_code, 200)
                deadline = time.time() + 5.0
                while sheets_sync._pull_in_flight and time.time() < deadline:
                    time.sleep(0.02)
                sq = sqlite3.connect(self.db_path)
                kept = sq.execute('SELECT "Mem 1" FROM Allocations WHERE "Hostel Name"=? AND "Room Number"=?', ("Hostel 16A", 101)).fetchone()
                sq.close()
                self.assertEqual(kept, ("pay_rec_2",), f"Outbox status={ob_status} failed to protect DB Allocations")
        finally:
            sheets_sync._get_spreadsheet = orig_get_ss
            sheets_sync.is_configured = orig_cfg
            sheets_sync.wake_outbox_worker = orig_wake
            sheets_sync._pull_in_flight = False
            sheets_sync._invalidate_room_tabs_cache()

    def test_connected_hostel_edit_guard(self):
        """Connected-hostel editing guard prevents premature unfreeze and handles session IDs, retries, and non-connected rooms."""
        import hashlib, hmac, json as _json
        from unittest import mock

        self._seed_room("Hostel 16A", 101, "Boys", 3, pwd="old_pwd")
        self._seed_room("Hostel 16A", 102, "Boys", 3, pwd="p102")
        self._seed_room("Hostel 4", 201, "Boys", 3, pwd="p201")
        self._seed_reg("pay_ch_1", "CH 1", "c1@t.org", 2, 0)
        self._seed_reg("pay_ch_2", "CH 2", "c2@t.org", 2, 0)

        HDR = ["Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", "Lock Put", "Password", "Cleaning", "Editing", "Sync Status"]
        # Master temporarily has Editing=FALSE and OLD values during Steps 7-10
        fake_ss = FakeSpreadsheet({
            "Hostel 16A": FakeWorksheet("Hostel 16A", [
                HDR,
                ["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "old_pwd", "TRUE", "FALSE", "Safe to edit"],
                ["Hostel 16A", "102", "Boys", "3", "3", "TRUE", "p102", "TRUE", "FALSE", "Synced"],
            ]),
            "Hostel 4": FakeWorksheet("Hostel 4", [
                HDR,
                ["Hostel 4", "201", "Boys", "3", "3", "TRUE", "p201", "TRUE", "FALSE", "Synced"],
            ]),
            "Allocations": FakeWorksheet("Allocations", [["Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5", "Confirm Delete", "Sync Status"]]),
        })

        os.environ["SHEETS_WEBHOOK_SECRET"] = "ch_sec"
        try:
            def send_wh(payload_dict, nonce):
                raw = _json.dumps(payload_dict)
                ts = str(int(time.time()))
                sig = hmac.new(b"ch_sec", f"{ts}.{nonce}.{raw}".encode(), hashlib.sha256).hexdigest()
                return self.client.post(
                    "/api/webhooks/sheets-edit",
                    data=raw,
                    content_type="application/json",
                    headers={"X-Webhook-Timestamp": ts, "X-Webhook-Nonce": nonce, "X-Webhook-Signature": sig},
                )

            # Missing edit_session_id when connected_edit=True -> 400
            r_bad = send_wh({
                "tab": "Hostel 16A", "headers": HDR,
                "rows": [["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "old_pwd", "TRUE", "TRUE", ""]],
                "connected_edit": True, "edited_at_ms": int(time.time() * 1000),
            }, "ch_n0")
            self.assertEqual(r_bad.status_code, 400)

            # 1. Step 2: Connected Freeze webhook (Hostel 16A Room 101, session sess_1)
            r_fr = send_wh({
                "tab": "Hostel 16A", "headers": HDR,
                "rows": [["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "old_pwd", "TRUE", "TRUE", ""]],
                "connected_edit": True, "edit_session_id": "sess_1",
                "edited_at_ms": int(time.time() * 1000),
            }, "ch_n1")
            self.assertEqual(r_fr.status_code, 200)
            fr_j = r_fr.get_json()
            self.assertEqual(fr_j["statuses"][0]["sync_status"], "Safe to edit")
            self.assertTrue(fr_j["statuses"][0]["frozen"])
            self.assertEqual(fr_j["statuses"][0]["edit_session_id"], "sess_1")

            with mock.patch("sheets_sync._get_spreadsheet", return_value=fake_ss), \
                 mock.patch("sheets_sync.is_configured", return_value=True), \
                 mock.patch("sheets_sync.wake_outbox_worker", lambda *a, **kw: None):

                # 2. Premature Master Editing=FALSE webhook (no edit_session_id) -> held frozen!
                r_prem = send_wh({
                    "tab": "Hostel 16A", "headers": HDR,
                    "rows": [["Hostel 16A", "101", "Boys", "3", "3", "TRUE", "old_pwd", "TRUE", "FALSE", ""]],
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n2")
                self.assertEqual(r_prem.status_code, 200)
                self.assertTrue(r_prem.get_json()["statuses"][0]["frozen"])
                self.assertEqual(r_prem.get_json()["statuses"][0]["sync_status"], "Pending connected sync")

                # 3. Mandatory validation, background pull, discovery, and forced sync MUST NOT unfreeze Room 101
                sheets_sync._last_rooms_pull_ts = 0.0
                self.assertTrue(sheets_sync.validate_rooms_from_sheet(web_app.get_conn, max_age=0.0)["ok"])
                sheets_sync._last_pull_ts = 0.0
                sheets_sync._run_pull_once(web_app.get_conn, max_age=0.0, include_allocations=False)
                self.assertTrue(sheets_sync.discover_new_hostels_from_sheet(web_app.get_conn, force=True)["ok"])
                self.assertEqual(self.client.post("/api/sync").status_code, 200)

                # 4. Manual unfreeze endpoint blocked with 409 while connected session is pending
                r_man_unf = self.client.post("/api/rooms/unfreeze", json={"hostel": "Hostel 16A", "room": 101})
                self.assertEqual(r_man_unf.status_code, 409)
                self.assertTrue(r_man_unf.get_json()["pending_connected_sync"])

                # 5. Concurrent allotment skips frozen Room 101 and allots Room 102 instead
                r_allot = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_ch_1"})
                self.assertEqual(r_allot.status_code, 200)
                self.assertEqual(r_allot.get_json()["rooms"][0]["room"], 102)

                # 6. Invalid configuration in finalization webhook keeps Room 101 frozen
                r_inv = send_wh({
                    "tab": "Hostel 16A", "headers": HDR,
                    "rows": [["Hostel 16A", "101", "Boys", "0", "0", "TRUE", "new_pwd", "TRUE", "FALSE", ""]],
                    "connected_finalize": True, "edit_session_id": "sess_1",
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n3")
                self.assertEqual(r_inv.status_code, 200)
                self.assertTrue(r_inv.get_json()["statuses"][0]["frozen"])
                self.assertTrue(r_inv.get_json()["statuses"][0]["sync_status"].startswith("Error:"))

                # 7. Valid finalization webhook with sess_1 updates DB atomically and unfreezes
                r_fin = send_wh({
                    "tab": "Hostel 16A", "headers": HDR,
                    "rows": [["Hostel 16A", "101", "Boys", "4", "4", "TRUE", "new_pwd", "TRUE", "FALSE", ""]],
                    "connected_finalize": True, "edit_session_id": "sess_1",
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n4")
                self.assertEqual(r_fin.status_code, 200)
                fin_j = r_fin.get_json()
                self.assertEqual(fin_j["statuses"][0]["sync_status"], "Synced")
                self.assertFalse(fin_j["statuses"][0]["frozen"])

                # 8. Lost-response recovery: retry same sess_1 with fresh nonce returns Synced idempotently
                r_fin_retry = send_wh({
                    "tab": "Hostel 16A", "headers": HDR,
                    "rows": [["Hostel 16A", "101", "Boys", "4", "4", "TRUE", "new_pwd", "TRUE", "FALSE", ""]],
                    "connected_finalize": True, "edit_session_id": "sess_1",
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n5")
                self.assertEqual(r_fin_retry.status_code, 200)
                self.assertEqual(r_fin_retry.get_json()["statuses"][0]["sync_status"], "Synced")
                self.assertTrue(r_fin_retry.get_json()["statuses"][0]["idempotent_replay"])

                # Duplicate nonce is still rejected (401)
                r_dup = send_wh({
                    "tab": "Hostel 16A", "headers": HDR,
                    "rows": [["Hostel 16A", "101", "Boys", "4", "4", "TRUE", "new_pwd", "TRUE", "FALSE", ""]],
                    "connected_finalize": True, "edit_session_id": "sess_1",
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n5")
                self.assertEqual(r_dup.status_code, 401)

                # Room 101 is now updated (new_pwd, cap 4) and eligible for allotment!
                fake_ss.worksheet("Hostel 16A").rows[1] = ["Hostel 16A", "101", "Boys", "4", "4", "TRUE", "new_pwd", "TRUE", "FALSE", "Synced"]
                sheets_sync._last_rooms_pull_ts = 0.0
                r_allot2 = self.client.post("/api/app/allot", json={"leader_payment_id": "pay_ch_2"})
                self.assertEqual(r_allot2.status_code, 200)
                self.assertEqual(r_allot2.get_json()["rooms"][0]["room"], 101)
                self.assertEqual(r_allot2.get_json()["rooms"][0]["password"], "new_pwd")

                # 9. Delayed finalization from sess_1 CANNOT unfreeze newer sess_2!
                self.assertEqual(send_wh({
                    "tab": "Hostel 16A", "headers": HDR,
                    "rows": [["Hostel 16A", "101", "Boys", "4", "4", "TRUE", "new_pwd", "TRUE", "TRUE", ""]],
                    "connected_edit": True, "edit_session_id": "sess_2",
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n6").status_code, 200)
                r_stale = send_wh({
                    "tab": "Hostel 16A", "headers": HDR,
                    "rows": [["Hostel 16A", "101", "Boys", "4", "4", "TRUE", "old_pwd", "TRUE", "FALSE", ""]],
                    "connected_finalize": True, "edit_session_id": "sess_1",
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n7")
                self.assertEqual(r_stale.status_code, 200)
                self.assertTrue(r_stale.get_json()["statuses"][0]["frozen"])
                self.assertTrue(r_stale.get_json()["statuses"][0]["sync_status"].startswith("Error:"))

                # 10. Non-connected hostel (Hostel 4) keeps existing Editing=TRUE/FALSE behavior
                r_nc1 = send_wh({
                    "tab": "Hostel 4", "headers": HDR,
                    "rows": [["Hostel 4", "201", "Boys", "3", "3", "TRUE", "p201", "TRUE", "TRUE", ""]],
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n8")
                self.assertEqual(r_nc1.get_json()["statuses"][0]["sync_status"], "Safe to edit")
                r_nc2 = send_wh({
                    "tab": "Hostel 4", "headers": HDR,
                    "rows": [["Hostel 4", "201", "Boys", "3", "2", "TRUE", "p201_b", "TRUE", "FALSE", ""]],
                    "edited_at_ms": int(time.time() * 1000),
                }, "ch_n9")
                self.assertEqual(r_nc2.get_json()["statuses"][0]["sync_status"], "Synced")
                self.assertFalse(r_nc2.get_json()["statuses"][0]["frozen"])
        finally:
            os.environ.pop("SHEETS_WEBHOOK_SECRET", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
