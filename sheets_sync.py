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
ALLOC_TAB = os.environ.get("ALLOC_SHEET_TAB", "Allotments").strip() or "Allotments"
ALLOTTED_TAB = os.environ.get("ALLOTTED_SHEET_TAB", "Allotted Rooms").strip() or "Allotted Rooms"

ALLOTTED_HEADERS = [
    "Payment ID", "Group Name", "Leader Name", "Email",
    "Total Males", "Total Females", "Total People",
    "Merged Members", "Allotted Rooms", "Room Passwords",
    "Note", "Allotted At", "Updated At",
]

# Prevent overlapping background pushes/pulls to the same sheet.
_sheet_lock = threading.Lock()
_pull_lock = threading.Lock()
_last_pull_ts = 0.0
PULL_INTERVAL_SEC = float(os.environ.get("SHEET_SYNC_INTERVAL", "5"))

# Pushes run in background threads. A forced pull (right before allotting) waits
# for them: reading the sheet while a push is still in flight would pull the
# pre-push rooms back into the DB and hand out a bed that is already taken.
_push_cond = threading.Condition()
_pending_pushes = 0


def _begin_push():
    global _pending_pushes
    with _push_cond:
        _pending_pushes += 1


def _end_push():
    global _pending_pushes
    with _push_cond:
        _pending_pushes -= 1
        _push_cond.notify_all()


def _run_push(fn):
    """Run a push in the background and count it until it finishes."""
    _begin_push()

    def _wrapped():
        try:
            fn()
        finally:
            _end_push()

    threading.Thread(target=_wrapped, daemon=True).start()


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


def _looks_like_rooms_tab(headers):
    """A tab is a rooms tab when it has room columns and is not an allocations tab."""
    hdr = [str(h).strip().lower() for h in headers]
    return (
        "room number" in hdr
        and ("capacity" in hdr or "beds" in hdr)
        and "mem 1" not in hdr
        and "payment id" not in hdr
    )


def _forced_room_tabs():
    return [t.strip() for t in os.environ.get("ROOM_SHEET_TABS", "").split(",") if t.strip()]


def _rooms_worksheets(ss):
    """The tabs that hold room rows: fixed ROOM_SHEET_TABS, or every rooms-looking tab.

    If any per-hostel tab exists (anything but the legacy 'Rooms' tab), the legacy
    tab is ignored so an old copy cannot shadow the per-hostel tabs.
    """
    forced = _forced_room_tabs()
    if forced:
        return [_get_or_create_tab(ss, title, ROOM_HEADERS) for title in forced]

    found = []
    for ws in ss.worksheets():
        try:
            headers = ws.row_values(1)
        except Exception:
            continue
        if _looks_like_rooms_tab(headers):
            found.append(ws)
    per_hostel = [ws for ws in found if str(ws.title).strip().lower() != "rooms"]
    return per_hostel or found


def read_room_records(ss):
    """Room rows from the single 'Rooms' tab OR one tab per hostel (e.g. 'Hostel 16A').

    'Hostel Name' comes from its own column when present, otherwise from the tab
    title, so a tab named 'Hostel 16A' only needs Room Number / Capacity columns.
    """
    by_key = {}
    for ws in _rooms_worksheets(ss):
        tab_name = str(ws.title).strip()
        for rec in ws.get_all_records():
            row = {str(k).strip(): v for k, v in rec.items()}
            hostel = str(row.get("Hostel Name") or row.get("Hostel") or "").strip()
            if not hostel and tab_name.lower() not in ("rooms", "room", "all rooms"):
                hostel = tab_name
            room_no = _to_int(row.get("Room Number"), default=-1)
            if not hostel or room_no < 0:
                continue
            row["Hostel Name"] = hostel
            by_key[(hostel, room_no)] = row
    return list(by_key.values())


def _room_tab_titles(ss):
    """Per-hostel room tabs to write into; [] means use the single 'Rooms' tab."""
    forced = _forced_room_tabs()
    if forced:
        return forced
    titles = []
    for ws in ss.worksheets():
        if str(ws.title).strip().lower() == "rooms":
            continue
        try:
            headers = ws.row_values(1)
        except Exception:
            continue
        if _looks_like_rooms_tab(headers):
            titles.append(str(ws.title).strip())
    return titles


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
                ws = _get_or_create_tab(ss, ALLOC_TAB, ALLOC_HEADERS)
                all_vals = ws.get_all_values()
                existing_hdr = all_vals[0] if all_vals else []
                if [h.strip() for h in existing_hdr] != ALLOC_HEADERS:
                    pad_len = max(len(existing_hdr), len(ALLOC_HEADERS))
                    hdr_row = ALLOC_HEADERS + [""] * (pad_len - len(ALLOC_HEADERS))
                    ws.update("A1", [hdr_row], value_input_option="USER_ENTERED")
                headers = ALLOC_HEADERS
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

    _run_push(_run)


def _build_allotted_rows(cur):
    """Build rows for the 'Allotted Rooms' summary sheet from live Allocations + Registrations."""
    cur.execute(
        'SELECT "Payment ID", "Merged Into" FROM Registrations WHERE "Merged Into" IS NOT NULL'
    )
    parent_map = {r[0]: r[1] for r in cur.fetchall() if r[1]}

    cur.execute(
        'SELECT a."Hostel Name", a."Room Number", r."Hostel Type", r."Password", '
        'a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5" '
        'FROM Allocations a '
        'JOIN Rooms r ON r."Hostel Name" = a."Hostel Name" AND r."Room Number" = a."Room Number" '
        'ORDER BY a."Hostel Name", a."Room Number"'
    )
    by_pid = {}
    for hostel, room_no, rtype, pwd, *mems in cur.fetchall():
        counts = {}
        for m in mems:
            if m:
                root_pid = parent_map.get(m, m)
                counts[root_pid] = counts.get(root_pid, 0) + 1
        for pid, beds in counts.items():
            by_pid.setdefault(pid, []).append({
                "hostel": hostel,
                "room": room_no,
                "type": rtype,
                "password": pwd or "",
                "beds": beds,
            })

    if not by_pid:
        return []

    pids = sorted(by_pid.keys())
    cur.execute(
        'SELECT "Payment ID", "Name", "Team Name", "Email", "Total Males", "Total Females" '
        'FROM Registrations WHERE "Payment ID" = ANY(%s)',
        (pids,),
    )
    reg_map = {r[0]: r for r in cur.fetchall()}

    cur.execute(
        'SELECT "Merged Into", "Payment ID", "Name", "Total Males", "Total Females" '
        'FROM Registrations WHERE "Merged Into" = ANY(%s) ORDER BY "Payment ID"',
        (pids,),
    )
    merged_map = {}
    for leader_pid, m_pid, m_name, mm, mf in cur.fetchall():
        merged_map.setdefault(leader_pid, []).append({
            "payment_id": m_pid,
            "name": m_name,
            "males": int(mm or 0),
            "females": int(mf or 0),
        })

    log_map = {}
    try:
        cur.execute(
            'SELECT payment_id, note, allotted_at, updated_at FROM allotment_logs WHERE payment_id = ANY(%s)',
            (pids,),
        )
        for pid, note, allotted_at, updated_at in cur.fetchall():
            log_map[pid] = {
                "note": note or "",
                "allotted_at": allotted_at.strftime("%Y-%m-%d %H:%M:%S") if allotted_at else "",
                "updated_at": updated_at.strftime("%Y-%m-%d %H:%M:%S") if updated_at else "",
            }
    except Exception:
        pass

    rows = []
    for pid in pids:
        reg = reg_map.get(pid)
        leader_name = reg[1] if reg else pid
        team_name = (reg[2] if reg else None) or leader_name
        email = (reg[3] if reg else None) or ""
        own_m = int(reg[4] or 0) if reg else 0
        own_f = int(reg[5] or 0) if reg else 0
        merged = merged_map.get(pid, [])
        tot_m = own_m + sum(m["males"] for m in merged)
        tot_f = own_f + sum(m["females"] for m in merged)
        merged_str = ", ".join(f"{m['name']} ({m['payment_id']})" for m in merged)
        rooms_list = by_pid[pid]
        rooms_str = ", ".join(f"{r['hostel']} - {r['room']} ({r['beds']} beds)" for r in rooms_list)
        pwds_str = ", ".join(f"{r['hostel']} {r['room']}: {r['password']}" for r in rooms_list if r["password"])
        linfo = log_map.get(pid, {})
        rows.append([
            pid,
            team_name,
            leader_name,
            email,
            tot_m,
            tot_f,
            tot_m + tot_f,
            merged_str,
            rooms_str,
            pwds_str,
            linfo.get("note", ""),
            linfo.get("allotted_at", ""),
            linfo.get("updated_at", ""),
        ])
    rows.sort(key=lambda r: (r[11] or "", r[0]), reverse=True)
    return rows


_allotted_state_lock = threading.Lock()
_allotted_running = False
_allotted_dirty = False


def push_allotted_rooms(get_conn):
    """Push the full 'Allotted Rooms' summary tab to Google Sheets (coalescing concurrent calls)."""
    global _allotted_running, _allotted_dirty
    if not is_configured():
        return

    with _allotted_state_lock:
        _allotted_dirty = True
        if _allotted_running:
            return
        _allotted_running = True

    def _run():
        global _allotted_running, _allotted_dirty
        try:
            while True:
                with _allotted_state_lock:
                    if not _allotted_dirty:
                        _allotted_running = False
                        return
                    _allotted_dirty = False

                conn = None
                rows = None
                try:
                    conn = get_conn()
                    cur = conn.cursor()
                    rows = _build_allotted_rows(cur)
                except Exception:
                    log.exception("Failed to build Allotted Rooms rows for Sheets push")
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass

                if rows is not None:
                    with _sheet_lock:
                        try:
                            ss = _get_spreadsheet()
                            ws = _get_or_create_tab(ss, ALLOTTED_TAB, ALLOTTED_HEADERS)
                            ws.clear()
                            ws.update("A1", [ALLOTTED_HEADERS] + rows, value_input_option="USER_ENTERED")
                        except Exception:
                            log.exception("Failed to push Allotted Rooms tab to Google Sheets")
        finally:
            with _allotted_state_lock:
                _allotted_running = False

    _run_push(_run)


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

    _run_push(_run)


def _run_pull_once(get_conn, max_age=0.0):
    global _last_pull_ts
    with _pull_lock:
        if max_age > 0 and (time.monotonic() - _last_pull_ts) < max_age:
            return {"synced": False, "reason": "Sheet data is already fresh."}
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


def pull_sheet_to_db(get_conn, force=False):
    """Pull Google Sheet -> PostgreSQL (non-blocking background refresh unless force=True)."""
    if not is_configured():
        return {"synced": False, "reason": "Google Sheets not configured."}

    now = time.monotonic()
    if not force:
        if (now - _last_pull_ts) < PULL_INTERVAL_SEC or _pull_lock.locked():
            return {"synced": False, "reason": "Recently synced."}
        threading.Thread(target=_run_pull_once, args=(get_conn,), daemon=True).start()
        return {"synced": False, "reason": "Background sync started."}

    return _run_pull_once(get_conn, max_age=max_age)


def refresh_from_sheet(get_conn, max_age=0.0, wait_seconds=20.0):
    """Sheet -> DB pull *now*, for callers that are about to decide room beds.

    max_age > 0 skips the pull when the last successful pull is newer than that,
    so display endpoints stay live without hammering the Sheets API.
    Returns the same shape as pull_sheet_to_db(force=True).
    """
    if not is_configured():
        return {"synced": False, "reason": "Google Sheets not configured."}

    if max_age > 0 and (time.monotonic() - _last_pull_ts) < max_age:
        return {"synced": False, "reason": "Sheet data is already fresh."}

    # Never read the sheet while one of our own pushes is still running.
    deadline = time.monotonic() + wait_seconds
    with _push_cond:
        while _pending_pushes > 0:
            left = deadline - time.monotonic()
            if left <= 0:
                log.warning("Skipping Sheet refresh: %s push(es) still running.", _pending_pushes)
                return {"synced": False, "reason": "Sheet push in progress."}
            _push_cond.wait(left)

    return _run_pull_once(get_conn, max_age=max_age)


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
        room_tabs = _room_tab_titles(ss)
        if room_tabs:
            # One tab per hostel: each tab holds only its own rooms.
            by_hostel = {}
            for row in room_rows:
                by_hostel.setdefault(str(row[0]).strip(), []).append(row)
            for title in room_tabs:
                ws_hostel = _get_or_create_tab(ss, title, ROOM_HEADERS)
                ws_hostel.clear()
                ws_hostel.update(
                    "A1", [ROOM_HEADERS] + by_hostel.get(title, []),
                    value_input_option="USER_ENTERED",
                )
        else:
            ws_room = _get_or_create_tab(ss, "Rooms", ROOM_HEADERS)
            ws_room.clear()
            ws_room.update("A1", [ROOM_HEADERS] + room_rows, value_input_option="USER_ENTERED")

        # 3. Allocations -> Sheet4 (leaves mock 'Allocations' tab untouched)
        cur.execute(
            'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" '
            'FROM Allocations ORDER BY "Hostel Name", "Room Number"'
        )
        alloc_rows = [
            [("" if v is None else str(v)) for v in row]
            for row in cur.fetchall()
        ]
        ws_alloc = _get_or_create_tab(ss, ALLOC_TAB, ALLOC_HEADERS)
        ws_alloc.clear()
        ws_alloc.update("A1", [ALLOC_HEADERS] + alloc_rows, value_input_option="USER_ENTERED")

        # 4. Allotted summary tab (Allotted Rooms)
        allotted_rows = _build_allotted_rows(cur)
        ws_allotted = _get_or_create_tab(ss, ALLOTTED_TAB, ALLOTTED_HEADERS)
        ws_allotted.clear()
        ws_allotted.update("A1", [ALLOTTED_HEADERS] + allotted_rows, value_input_option="USER_ENTERED")

    return {
        "registrations": len(reg_rows),
        "rooms": len(room_rows),
        "allocations": len(alloc_rows),
        "allotted_rooms": len(allotted_rows),
    }


def sync_all_from_sheet(conn):
    """Pull Registrations, Rooms, and Allocations from Google Sheets into PostgreSQL."""
    if not is_configured():
        raise RuntimeError("Google Sheets env vars (GOOGLE_SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON) are not set.")

    with _sheet_lock:
        ss = _get_spreadsheet()
        reg_records = _get_or_create_tab(ss, "Registrations", REG_HEADERS).get_all_records()
        room_records = read_room_records(ss)
        if not room_records:
            # First run on an empty sheet: create the tab so it can be filled in.
            _get_or_create_tab(ss, "Rooms", ROOM_HEADERS)
        alloc_records = _get_or_create_tab(ss, ALLOC_TAB, ALLOC_HEADERS).get_all_records()

    cur = conn.cursor()
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")

    # 1. Upsert Registrations (first pass without Merged Into to satisfy FK order)
    reg_params = []
    merges = []
    for r in reg_records:
        pid = str(r.get("Payment ID", "")).strip()
        if not pid:
            continue
        amt_raw = str(r.get("Amount", "")).strip()
        amt = float(amt_raw) if amt_raw else None
        reg_at = str(r.get("Registered At", "")).strip() or None
        merged_into = str(r.get("Merged Into", "")).strip() or None
        if merged_into and merged_into != pid:
            merges.append((merged_into, pid))
        reg_params.append((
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
        ))
    reg_count = len(reg_params)
    if reg_params:
        cur.executemany(
            'INSERT INTO Registrations ("Payment ID", "Name", "Email", "Team Name", "Phone", '
            '"Total Males", "Total Females", "Ticket Type", "Amount", "Status", "Registered At", "QR Generated") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) '
            'ON CONFLICT ("Payment ID") DO UPDATE SET '
            '"Name" = EXCLUDED."Name", "Email" = EXCLUDED."Email", "Team Name" = EXCLUDED."Team Name", '
            '"Phone" = EXCLUDED."Phone", "Total Males" = EXCLUDED."Total Males", '
            '"Total Females" = EXCLUDED."Total Females", "Ticket Type" = EXCLUDED."Ticket Type", '
            '"Amount" = EXCLUDED."Amount", "Status" = EXCLUDED."Status", '
            '"Registered At" = EXCLUDED."Registered At", "QR Generated" = EXCLUDED."QR Generated"',
            reg_params,
        )

    # Second pass: apply Merged Into
    cur.execute('UPDATE Registrations SET "Merged Into" = NULL')
    if merges:
        cur.executemany(
            'UPDATE Registrations SET "Merged Into" = %s WHERE "Payment ID" = %s',
            merges,
        )

    # 2. Upsert Rooms
    # A per-hostel tab may leave out Hostel Type / Capacity; keep the type already
    # known for that room instead of flipping it to Boys.
    cur.execute('SELECT "Hostel Name", "Room Number", "Hostel Type" FROM Rooms')
    existing_types = {
        (str(h).strip(), _to_int(r, default=-1)): t
        for h, r, t in cur.fetchall()
    }

    room_params = []
    for rm in room_records:
        hostel = str(rm.get("Hostel Name", "")).strip()
        room_no = _to_int(rm.get("Room Number"), default=-1)
        if not hostel or room_no < 0:
            continue
        cap_raw = str(rm.get("Capacity") or rm.get("Beds") or "").strip()
        cap = _to_int(cap_raw, default=1)
        bed = _to_int(rm.get("Bed"), default=cap)
        raw_type = str(rm.get("Hostel Type") or rm.get("Type") or "").strip().lower()
        if raw_type in ("girls", "girl", "female", "f"):
            htype = "Girls"
        elif raw_type in ("boys", "boy", "male", "m"):
            htype = "Boys"
        else:
            htype = existing_types.get((hostel, room_no)) or "Boys"
        pwd = str(rm.get("Password") or rm.get("Room Password") or "").strip() or None
        cleaning = _to_bool(rm.get("Cleaning")) if "Cleaning" in rm else True
        room_params.append((
            hostel, room_no, htype, cap, bed,
            _to_bool(rm.get("Lock Put")), pwd, cleaning,
        ))
    room_count = len(room_params)
    if room_params:
        cur.executemany(
            'INSERT INTO Rooms ("Hostel Name", "Room Number", "Hostel Type", "Capacity", '
            '"Bed", "Lock Put", "Password", "Cleaning") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s) '
            'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
            '"Hostel Type" = EXCLUDED."Hostel Type", "Capacity" = EXCLUDED."Capacity", '
            '"Bed" = EXCLUDED."Bed", "Lock Put" = EXCLUDED."Lock Put", '
            '"Password" = EXCLUDED."Password", "Cleaning" = EXCLUDED."Cleaning"',
            room_params,
        )

    # 3. Upsert Allocations
    alloc_deletes = []
    alloc_upserts = []
    for al in alloc_records:
        hostel = str(al.get("Hostel Name", "")).strip()
        room_no = _to_int(al.get("Room Number"), default=-1)
        if not hostel or room_no < 0:
            continue
        mems = [str(al.get(f"Mem {i}", "")).strip() or None for i in range(1, 6)]
        if not any(mems):
            alloc_deletes.append((hostel, room_no))
        else:
            alloc_upserts.append((hostel, room_no, *mems))

    if alloc_deletes:
        cur.executemany(
            'DELETE FROM Allocations WHERE "Hostel Name" = %s AND "Room Number" = %s',
            alloc_deletes,
        )
    alloc_count = len(alloc_upserts)
    if alloc_upserts:
        cur.executemany(
            'INSERT INTO Allocations ("Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s) '
            'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
            '"Mem 1" = EXCLUDED."Mem 1", "Mem 2" = EXCLUDED."Mem 2", "Mem 3" = EXCLUDED."Mem 3", '
            '"Mem 4" = EXCLUDED."Mem 4", "Mem 5" = EXCLUDED."Mem 5"',
            alloc_upserts,
        )

    conn.commit()
    return {
        "registrations": reg_count,
        "rooms": room_count,
        "allocations": alloc_count,
    }
