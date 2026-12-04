"""
Bidirectional Google Sheets <-> PostgreSQL sync for Hospi Desk & App.

Environment variables (all optional; if unset, sync is a safe no-op):
  GOOGLE_SHEET_ID           Spreadsheet ID from the Google Sheets URL
  GOOGLE_SERVICE_ACCOUNT_JSON  Service account JSON string (or path to .json file)
  SHEET_SYNC_INTERVAL       Seconds between automatic Sheet -> DB pulls (default: 30)
  SHEET_REG_TAB             Worksheet name for registrations (default: Registrations)
  SHEET_ROOMS_TAB           Worksheet name for rooms (default: Rooms)
  SHEET_ALLOC_TAB           Worksheet name for allocations (default: Allocations)
"""

import json
import logging
import os
import threading
import time

import gspread
from google.oauth2.service_account import Credentials

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

_pull_lock = threading.Lock()
_last_pull_ts = 0.0


def _sheet_id():
    return os.environ.get("GOOGLE_SHEET_ID", "").strip()


def _sa_source():
    return os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()


def is_enabled():
    return bool(_sheet_id() and _sa_source())


def _sync_interval():
    try:
        return max(5, int(os.environ.get("SHEET_SYNC_INTERVAL", "30")))
    except ValueError:
        return 30


def _get_spreadsheet():
    raw = _sa_source()
    if raw.startswith("{"):
        info = json.loads(raw)
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    else:
        creds = Credentials.from_service_account_file(raw, scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open_by_key(_sheet_id())


def _col_letter(idx_1based):
    result = ""
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result


def _parse_bool(val):
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes", "y")


def _parse_int(val, default=0):
    try:
        s = str(val or "").strip()
        return int(float(s)) if s else default
    except (ValueError, TypeError):
        return default


# ------------------------------------------------------------------ DB -> SHEET
def push_registration_updates(get_conn_fn, payment_ids):
    """Push QR Generated & Merged Into updates for specific Payment IDs to the Sheet."""
    if not is_enabled() or not payment_ids:
        return

    pids = list({p for p in payment_ids if p})

    def _worker():
        conn = None
        try:
            conn = get_conn_fn()
            cur = conn.cursor()
            cur.execute(
                'SELECT "Payment ID", "QR Generated", "Merged Into" '
                'FROM Registrations WHERE "Payment ID" = ANY(%s)',
                (pids,),
            )
            db_rows = {
                r[0]: {"QR Generated": r[1] or "", "Merged Into": r[2] or ""}
                for r in cur.fetchall()
            }
            if not db_rows:
                return

            ss = _get_spreadsheet()
            ws = ss.worksheet(os.environ.get("SHEET_REG_TAB", "Registrations"))
            all_vals = ws.get_all_values()
            if not all_vals:
                return

            headers = all_vals[0]
            col_map = {h.strip(): i + 1 for i, h in enumerate(headers)}
            pid_col = col_map.get("Payment ID")
            if not pid_col:
                return

            # Ensure QR Generated and Merged Into columns exist in the sheet header.
            for needed in ("QR Generated", "Merged Into"):
                if needed not in col_map:
                    new_idx = len(headers) + 1
                    headers.append(needed)
                    col_map[needed] = new_idx
                    ws.update_cell(1, new_idx, needed)

            updates = []
            for row_idx, row in enumerate(all_vals[1:], start=2):
                pid = row[pid_col - 1].strip() if len(row) >= pid_col else ""
                if pid in db_rows:
                    for field in ("QR Generated", "Merged Into"):
                        c_idx = col_map[field]
                        updates.append({
                            "range": f"{_col_letter(c_idx)}{row_idx}",
                            "values": [[db_rows[pid][field]]],
                        })
            if updates:
                ws.batch_update(updates)
        except Exception:
            log.exception("push_registration_updates failed for %s", pids)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    threading.Thread(target=_worker, daemon=True).start()


def push_allocations_updates(get_conn_fn, room_keys):
    """Push allotted room rows (Hostel Name, Room Number, Mem 1..5) to the Allocations sheet."""
    if not is_enabled() or not room_keys:
        return

    keys = list({(h, int(r)) for h, r in room_keys})

    def _worker():
        conn = None
        try:
            conn = get_conn_fn()
            cur = conn.cursor()
            db_rows = {}
            for hostel, room_no in keys:
                cur.execute(
                    'SELECT "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" '
                    'FROM Allocations WHERE "Hostel Name" = %s AND "Room Number" = %s',
                    (hostel, room_no),
                )
                row = cur.fetchone()
                if row:
                    db_rows[(hostel, room_no)] = [m or "" for m in row]

            if not db_rows:
                return

            ss = _get_spreadsheet()
            tab_name = os.environ.get("SHEET_ALLOC_TAB", "Allocations")
            try:
                ws = ss.worksheet(tab_name)
            except gspread.WorksheetNotFound:
                ws = ss.add_worksheet(title=tab_name, rows=1000, cols=8)
                ws.append_row(
                    ["Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5"]
                )

            all_vals = ws.get_all_values()
            if not all_vals:
                ws.append_row(
                    ["Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5"]
                )
                all_vals = ws.get_all_values()

            headers = all_vals[0]
            col_map = {h.strip(): i + 1 for i, h in enumerate(headers)}
            h_col = col_map.get("Hostel Name", 1)
            r_col = col_map.get("Room Number", 2)

            existing_row_idx = {}
            for idx, row in enumerate(all_vals[1:], start=2):
                h = row[h_col - 1].strip() if len(row) >= h_col else ""
                r = _parse_int(row[r_col - 1] if len(row) >= r_col else "", -1)
                if h and r >= 0:
                    existing_row_idx[(h, r)] = idx

            updates = []
            to_append = []
            mem_cols = ["Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5"]
            for (hostel, room_no), mems in db_rows.items():
                if (hostel, room_no) in existing_row_idx:
                    r_idx = existing_row_idx[(hostel, room_no)]
                    for i, mc in enumerate(mem_cols):
                        c_idx = col_map.get(mc, 3 + i)
                        updates.append({
                            "range": f"{_col_letter(c_idx)}{r_idx}",
                            "values": [[mems[i]]],
                        })
                else:
                    to_append.append([hostel, room_no, *mems])

            if updates:
                ws.batch_update(updates)
            if to_append:
                ws.append_rows(to_append)
        except Exception:
            log.exception("push_allocations_updates failed for %s", keys)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    threading.Thread(target=_worker, daemon=True).start()


# ------------------------------------------------------------------ SHEET -> DB
def pull_sheet_to_db(get_conn_fn, force=False):
    """Pull Registrations, Rooms, and Allocations from Google Sheets into PostgreSQL."""
    global _last_pull_ts
    if not is_enabled():
        return {"synced": False, "reason": "Google Sheets sync is not configured."}

    now = time.time()
    if not force and (now - _last_pull_ts) < _sync_interval():
        return {"synced": False, "reason": "throttled"}

    if not _pull_lock.acquire(blocking=force):
        return {"synced": False, "reason": "sync_in_progress"}

    conn = None
    counts = {"registrations": 0, "rooms": 0, "allocations": 0}
    try:
        if not force and (time.time() - _last_pull_ts) < _sync_interval():
            return {"synced": False, "reason": "throttled"}

        ss = _get_spreadsheet()
        conn = get_conn_fn()
        cur = conn.cursor()

        # 1. Registrations
        reg_tab = os.environ.get("SHEET_REG_TAB", "Registrations")
        try:
            reg_ws = ss.worksheet(reg_tab)
            reg_rows = reg_ws.get_all_records()
            merged_pairs = []
            for r in reg_rows:
                pid = str(r.get("Payment ID", "")).strip()
                name = str(r.get("Name", "")).strip()
                if not pid or not name:
                    continue
                email = str(r.get("Email", "")).strip() or None
                team = str(r.get("Team Name", "")).strip() or None
                phone = str(r.get("Phone", "")).strip() or None
                males = _parse_int(r.get("Total Males", 0))
                females = _parse_int(r.get("Total Females", 0))
                ticket = str(r.get("Ticket Type", "")).strip() or None
                amt_raw = str(r.get("Amount", "")).strip()
                amount = float(amt_raw) if amt_raw else None
                status = str(r.get("Status", "")).strip() or None
                qr_gen = str(r.get("QR Generated", "")).strip() or None
                merged_into = str(r.get("Merged Into", "")).strip() or None
                if merged_into:
                    merged_pairs.append((pid, merged_into))

                cur.execute(
                    'INSERT INTO Registrations ('
                    '"Payment ID", "Name", "Email", "Team Name", "Phone", '
                    '"Total Males", "Total Females", "Ticket Type", "Amount", '
                    '"Status", "QR Generated"'
                    ') VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) '
                    'ON CONFLICT ("Payment ID") DO UPDATE SET '
                    '"Name" = EXCLUDED."Name", '
                    '"Email" = EXCLUDED."Email", '
                    '"Team Name" = EXCLUDED."Team Name", '
                    '"Phone" = EXCLUDED."Phone", '
                    '"Total Males" = EXCLUDED."Total Males", '
                    '"Total Females" = EXCLUDED."Total Females", '
                    '"Ticket Type" = EXCLUDED."Ticket Type", '
                    '"Amount" = EXCLUDED."Amount", '
                    '"Status" = EXCLUDED."Status", '
                    '"QR Generated" = COALESCE(EXCLUDED."QR Generated", Registrations."QR Generated")',
                    (pid, name, email, team, phone, males, females, ticket, amount, status, qr_gen),
                )
                counts["registrations"] += 1

            # Apply Merged Into after all Payment IDs exist (to satisfy FK constraint).
            for pid, leader_pid in merged_pairs:
                cur.execute(
                    'UPDATE Registrations SET "Merged Into" = %s WHERE "Payment ID" = %s',
                    (leader_pid, pid),
                )
        except gspread.WorksheetNotFound:
            pass

        # 2. Rooms (optional)
        rooms_tab = os.environ.get("SHEET_ROOMS_TAB", "Rooms")
        try:
            rooms_ws = ss.worksheet(rooms_tab)
            for r in rooms_ws.get_all_records():
                hostel = str(r.get("Hostel Name", "")).strip()
                room_no = _parse_int(r.get("Room Number", -1), -1)
                if not hostel or room_no < 0:
                    continue
                htype = str(r.get("Hostel Type", "Boys")).strip() or "Boys"
                cap = _parse_int(r.get("Capacity", 0))
                bed = _parse_int(r.get("Bed", cap))
                lock_put = _parse_bool(r.get("Lock Put", False))
                password = str(r.get("Password", "")).strip() or None
                cleaning = _parse_bool(r.get("Cleaning", False))
                cur.execute(
                    'INSERT INTO Rooms ('
                    '"Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", '
                    '"Lock Put", "Password", "Cleaning"'
                    ') VALUES (%s, %s, %s, %s, %s, %s, %s, %s) '
                    'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
                    '"Hostel Type" = EXCLUDED."Hostel Type", '
                    '"Capacity" = EXCLUDED."Capacity", '
                    '"Bed" = EXCLUDED."Bed", '
                    '"Lock Put" = EXCLUDED."Lock Put", '
                    '"Password" = EXCLUDED."Password", '
                    '"Cleaning" = EXCLUDED."Cleaning"',
                    (hostel, room_no, htype, cap, bed, lock_put, password, cleaning),
                )
                counts["rooms"] += 1
        except gspread.WorksheetNotFound:
            pass

        # 3. Allocations (optional)
        alloc_tab = os.environ.get("SHEET_ALLOC_TAB", "Allocations")
        try:
            alloc_ws = ss.worksheet(alloc_tab)
            for r in alloc_ws.get_all_records():
                hostel = str(r.get("Hostel Name", "")).strip()
                room_no = _parse_int(r.get("Room Number", -1), -1)
                if not hostel or room_no < 0:
                    continue
                mems = [str(r.get(f"Mem {i}", "")).strip() or None for i in range(1, 6)]
                cur.execute(
                    'INSERT INTO Allocations ("Hostel Name", "Room Number", '
                    '"Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5") '
                    'VALUES (%s, %s, %s, %s, %s, %s, %s) '
                    'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
                    '"Mem 1" = EXCLUDED."Mem 1", "Mem 2" = EXCLUDED."Mem 2", '
                    '"Mem 3" = EXCLUDED."Mem 3", "Mem 4" = EXCLUDED."Mem 4", '
                    '"Mem 5" = EXCLUDED."Mem 5"',
                    (hostel, room_no, *mems),
                )
                counts["allocations"] += 1
        except gspread.WorksheetNotFound:
            pass

        conn.commit()
        _last_pull_ts = time.time()
        return {"synced": True, "counts": counts}
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        log.exception("pull_sheet_to_db failed")
        return {"synced": False, "error": str(e)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _pull_lock.release()
