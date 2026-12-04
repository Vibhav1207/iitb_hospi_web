"""
Two-way sync between PostgreSQL and Google Sheets.

Required environment variables (sync is a no-op if not set):
  GOOGLE_SHEET_ID            The spreadsheet ID from the Google Sheets URL
  GOOGLE_SERVICE_ACCOUNT_JSON  Full JSON string of the Google Service Account key
                               (or set GOOGLE_SERVICE_ACCOUNT_FILE to a local .json path)
"""

import json
import logging
import os
import threading
import time

import gspread
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

REG_HEADERS = [
    "Payment ID", "Name", "Email", "Team Name", "Phone",
    "Total Males", "Total Females", "Ticket Type", "Amount",
    "Status", "Registered At", "QR Generated", "Merged Into",
]
ROOM_HEADERS = [
    "Hostel Name", "Room Number", "Hostel Type", "Capacity",
    "Bed", "Lock Put", "Password", "Cleaning",
]
ALLOC_HEADERS = [
    "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5",
]

# Prevent overlapping background pushes/pulls to the same sheet.
_sheet_lock = threading.Lock()
_pull_lock = threading.Lock()
_last_pull_ts = 0.0
PULL_INTERVAL_SEC = float(os.environ.get("SHEET_SYNC_INTERVAL", "10"))


def is_configured():
    return bool(
        os.environ.get("GOOGLE_SHEET_ID")
        and (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE"))
    )


def _get_spreadsheet():
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    raw_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    json_file = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    if raw_json:
        info = json.loads(raw_json)
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    elif json_file:
        creds = Credentials.from_service_account_file(json_file, scopes=SCOPES)
    else:
        raise RuntimeError("Google Service Account credentials not configured.")
    client = gspread.authorize(creds)
    return client.open_by_key(sheet_id)


def _get_or_create_tab(ss, title, headers):
    try:
        ws = ss.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = ss.add_worksheet(title=title, rows=1200, cols=len(headers))
        ws.update("A1", [headers])
        return ws
    first_row = ws.row_values(1)
    if not first_row:
        ws.update("A1", [headers])
    return ws


def _to_bool(val):
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes", "y")


def _to_int(val, default=0):
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def push_allocations_updates(get_conn, touched_rooms):
    """Push updated allocation rows for (hostel, room) pairs to Google Sheets in a background thread."""
    if not is_configured() or not touched_rooms:
        return

    targets = list({(str(h).strip(), int(r)) for h, r in touched_rooms})

    def _run():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            room_rows = []
            for hostel, room_no in targets:
                cur.execute(
                    'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" '
                    'FROM Allocations WHERE "Hostel Name" = %s AND "Room Number" = %s',
                    (hostel, room_no),
                )
                row = cur.fetchone()
                if row:
                    room_rows.append({
                        "hostel": row[0],
                        "room": row[1],
                        "members": [("" if v is None else str(v)) for v in row[2:]],
                    })
                else:
                    room_rows.append({"hostel": hostel, "room": room_no, "members": [""] * 5})
        except Exception:
            log.exception("Failed to read allocations from DB for Sheets push")
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        with _sheet_lock:
            try:
                ss = _get_spreadsheet()
                ws = _get_or_create_tab(ss, "Allocations", ALLOC_HEADERS)
                all_vals = ws.get_all_values()
                headers = all_vals[0] if all_vals else ALLOC_HEADERS
                idx_map = {}
                for r_i, row in enumerate(all_vals[1:], start=2):
                    if len(row) >= 2:
                        idx_map[(row[0].strip(), str(row[1]).strip())] = r_i

                updates = []
                appends = []
                for rr in room_rows:
                    key = (str(rr["hostel"]).strip(), str(rr["room"]).strip())
                    padded_members = (list(rr["members"]) + [""] * 5)[:5]
                    values = [rr["hostel"], rr["room"], *padded_members]
                    if key in idx_map:
                        row_num = idx_map[key]
                        end_a1 = rowcol_to_a1(row_num, len(headers))
                        updates.append({"range": f"A{row_num}:{end_a1}", "values": [values]})
                    else:
                        appends.append(values)

                if updates:
                    ws.batch_update(updates)
                if appends:
                    ws.append_rows(appends, value_input_option="USER_ENTERED")
            except Exception:
                log.exception("Failed to push allocations to Google Sheets")

    threading.Thread(target=_run, daemon=True).start()


def push_registration_updates(get_conn, pids):
    """Push 'QR Generated' and 'Merged Into' updates for pids to the Registrations sheet tab."""
    if not is_configured() or not pids:
        return

    targets = [str(p).strip() for p in dict.fromkeys(pids) if str(p).strip()]
    if not targets:
        return

    def _run():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            cur.execute(
                'SELECT "Payment ID", "QR Generated", "Merged Into" '
                'FROM Registrations WHERE "Payment ID" = ANY(%s)',
                (targets,),
            )
            db_map = {
                row[0].strip(): {
                    "QR Generated": "" if row[1] is None else str(row[1]),
                    "Merged Into": "" if row[2] is None else str(row[2]),
                }
                for row in cur.fetchall()
            }
        except Exception:
            log.exception("Failed to read registrations from DB for Sheets push")
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if not db_map:
            return

        with _sheet_lock:
            try:
                ss = _get_spreadsheet()
                ws = _get_or_create_tab(ss, "Registrations", REG_HEADERS)
                all_vals = ws.get_all_values()
                if not all_vals:
                    return
                headers = all_vals[0]
                for col_name in ("QR Generated", "Merged Into"):
                    if col_name not in headers:
                        headers.append(col_name)
                        ws.update(rowcol_to_a1(1, len(headers)), [[col_name]])

                pid_col = headers.index("Payment ID")
                qr_col = headers.index("QR Generated") + 1
                merge_col = headers.index("Merged Into") + 1

                updates = []
                for r_i, row in enumerate(all_vals[1:], start=2):
                    if len(row) > pid_col:
                        pid = row[pid_col].strip()
                        if pid in db_map:
                            updates.append({
                                "range": rowcol_to_a1(r_i, qr_col),
                                "values": [[db_map[pid]["QR Generated"]]],
                            })
                            updates.append({
                                "range": rowcol_to_a1(r_i, merge_col),
                                "values": [[db_map[pid]["Merged Into"]]],
                            })
                if updates:
                    ws.batch_update(updates)
            except Exception:
                log.exception("Failed to push registration updates to Google Sheets")

    threading.Thread(target=_run, daemon=True).start()


def pull_sheet_to_db(get_conn, force=False):
    """Pull Google Sheet -> PostgreSQL (throttled unless force=True)."""
    global _last_pull_ts
    if not is_configured():
        return {"synced": False, "reason": "Google Sheets not configured."}

    now = time.monotonic()
    if not force and (now - _last_pull_ts) < PULL_INTERVAL_SEC:
        return {"synced": False, "reason": "Recently synced."}

    with _pull_lock:
        now = time.monotonic()
        if not force and (now - _last_pull_ts) < PULL_INTERVAL_SEC:
            return {"synced": False, "reason": "Recently synced."}

        conn = None
        try:
            conn = get_conn()
            counts = sync_all_from_sheet(conn)
            _last_pull_ts = time.monotonic()
            return {"synced": True, **counts}
        except Exception as e:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            log.exception("Failed to pull Google Sheet into DB")
            return {"synced": False, "error": str(e)}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def sync_all_to_sheet(conn):
    """Full DB -> Google Sheet overwrite for Registrations, Rooms, and Allocations."""
    if not is_configured():
        raise RuntimeError("Google Sheets env vars (GOOGLE_SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON) are not set.")

    cur = conn.cursor()
    with _sheet_lock:
        ss = _get_spreadsheet()

        # 1. Registrations
        cur.execute(
            'SELECT "Payment ID", "Name", "Email", "Team Name", "Phone", '
            '"Total Males", "Total Females", "Ticket Type", "Amount", '
            '"Status", "Registered At", "QR Generated", "Merged Into" '
            'FROM Registrations ORDER BY "Payment ID"'
        )
        reg_rows = [
            [("" if v is None else str(v)) for v in row]
            for row in cur.fetchall()
        ]
        ws_reg = _get_or_create_tab(ss, "Registrations", REG_HEADERS)
        ws_reg.clear()
        ws_reg.update("A1", [REG_HEADERS] + reg_rows, value_input_option="USER_ENTERED")

        # 2. Rooms
        cur.execute(
            'SELECT "Hostel Name", "Room Number", "Hostel Type", "Capacity", '
            '"Bed", "Lock Put", "Password", "Cleaning" '
            'FROM Rooms ORDER BY "Hostel Name", "Room Number"'
        )
        room_rows = [
            [("" if v is None else ("TRUE" if isinstance(v, bool) and v else ("FALSE" if isinstance(v, bool) else str(v)))) for v in row]
            for row in cur.fetchall()
        ]
        ws_room = _get_or_create_tab(ss, "Rooms", ROOM_HEADERS)
        ws_room.clear()
        ws_room.update("A1", [ROOM_HEADERS] + room_rows, value_input_option="USER_ENTERED")

        # 3. Allocations
        cur.execute(
            'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" '
            'FROM Allocations ORDER BY "Hostel Name", "Room Number"'
        )
        alloc_rows = [
            [("" if v is None else str(v)) for v in row]
            for row in cur.fetchall()
        ]
        ws_alloc = _get_or_create_tab(ss, "Allocations", ALLOC_HEADERS)
        ws_alloc.clear()
        ws_alloc.update("A1", [ALLOC_HEADERS] + alloc_rows, value_input_option="USER_ENTERED")

    return {
        "registrations": len(reg_rows),
        "rooms": len(room_rows),
        "allocations": len(alloc_rows),
    }


def sync_all_from_sheet(conn):
    """Pull Registrations, Rooms, and Allocations from Google Sheets into PostgreSQL."""
    if not is_configured():
        raise RuntimeError("Google Sheets env vars (GOOGLE_SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON) are not set.")

    with _sheet_lock:
        ss = _get_spreadsheet()
        reg_records = _get_or_create_tab(ss, "Registrations", REG_HEADERS).get_all_records()
        room_records = _get_or_create_tab(ss, "Rooms", ROOM_HEADERS).get_all_records()
        alloc_records = _get_or_create_tab(ss, "Allocations", ALLOC_HEADERS).get_all_records()

    cur = conn.cursor()
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")

    # 1. Upsert Registrations (first pass without Merged Into to satisfy FK order)
    reg_count = 0
    merges = []
    for r in reg_records:
        pid = str(r.get("Payment ID", "")).strip()
        if not pid:
            continue
        reg_count += 1
        amt_raw = str(r.get("Amount", "")).strip()
        amt = float(amt_raw) if amt_raw else None
        reg_at = str(r.get("Registered At", "")).strip() or None
        merged_into = str(r.get("Merged Into", "")).strip() or None
        if merged_into:
            merges.append((merged_into, pid))

        cur.execute(
            'INSERT INTO Registrations ("Payment ID", "Name", "Email", "Team Name", "Phone", '
            '"Total Males", "Total Females", "Ticket Type", "Amount", "Status", "Registered At", "QR Generated") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) '
            'ON CONFLICT ("Payment ID") DO UPDATE SET '
            '"Name" = EXCLUDED."Name", "Email" = EXCLUDED."Email", "Team Name" = EXCLUDED."Team Name", '
            '"Phone" = EXCLUDED."Phone", "Total Males" = EXCLUDED."Total Males", '
            '"Total Females" = EXCLUDED."Total Females", "Ticket Type" = EXCLUDED."Ticket Type", '
            '"Amount" = EXCLUDED."Amount", "Status" = EXCLUDED."Status", '
            '"Registered At" = EXCLUDED."Registered At", "QR Generated" = EXCLUDED."QR Generated"',
            (
                pid,
                str(r.get("Name", "")).strip() or pid,
                str(r.get("Email", "")).strip() or None,
                str(r.get("Team Name", "")).strip() or None,
                str(r.get("Phone", "")).strip() or None,
                _to_int(r.get("Total Males")),
                _to_int(r.get("Total Females")),
                str(r.get("Ticket Type", "")).strip() or None,
                amt,
                str(r.get("Status", "")).strip() or None,
                reg_at,
                str(r.get("QR Generated", "")).strip() or None,
            ),
        )

    # Second pass: apply Merged Into
    cur.execute('UPDATE Registrations SET "Merged Into" = NULL')
    for leader_pid, member_pid in merges:
        if leader_pid != member_pid:
            cur.execute(
                'UPDATE Registrations SET "Merged Into" = %s WHERE "Payment ID" = %s',
                (leader_pid, member_pid),
            )

    # 2. Upsert Rooms
    room_count = 0
    for rm in room_records:
        hostel = str(rm.get("Hostel Name", "")).strip()
        room_no = _to_int(rm.get("Room Number"), default=-1)
        if not hostel or room_no < 0:
            continue
        room_count += 1
        cap = _to_int(rm.get("Capacity"), default=1)
        bed = _to_int(rm.get("Bed"), default=cap)
        cur.execute(
            'INSERT INTO Rooms ("Hostel Name", "Room Number", "Hostel Type", "Capacity", '
            '"Bed", "Lock Put", "Password", "Cleaning") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s) '
            'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
            '"Hostel Type" = EXCLUDED."Hostel Type", "Capacity" = EXCLUDED."Capacity", '
            '"Bed" = EXCLUDED."Bed", "Lock Put" = EXCLUDED."Lock Put", '
            '"Password" = EXCLUDED."Password", "Cleaning" = EXCLUDED."Cleaning"',
            (
                hostel, room_no,
                str(rm.get("Hostel Type", "")).strip() or "Boys",
                cap, bed,
                _to_bool(rm.get("Lock Put")),
                str(rm.get("Password", "")).strip() or None,
                _to_bool(rm.get("Cleaning")),
            ),
        )

    # 3. Upsert Allocations
    alloc_count = 0
    for al in alloc_records:
        hostel = str(al.get("Hostel Name", "")).strip()
        room_no = _to_int(al.get("Room Number"), default=-1)
        if not hostel or room_no < 0:
            continue
        mems = [str(al.get(f"Mem {i}", "")).strip() or None for i in range(1, 6)]
        if not any(mems):
            cur.execute(
                'DELETE FROM Allocations WHERE "Hostel Name" = %s AND "Room Number" = %s',
                (hostel, room_no),
            )
            continue
        alloc_count += 1
        cur.execute(
            'INSERT INTO Allocations ("Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s) '
            'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
            '"Mem 1" = EXCLUDED."Mem 1", "Mem 2" = EXCLUDED."Mem 2", "Mem 3" = EXCLUDED."Mem 3", '
            '"Mem 4" = EXCLUDED."Mem 4", "Mem 5" = EXCLUDED."Mem 5"',
            (hostel, room_no, *mems),
        )

    conn.commit()
    return {
        "registrations": reg_count,
        "rooms": room_count,
        "allocations": alloc_count,
    }
