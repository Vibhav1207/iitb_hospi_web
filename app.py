"""
Techfest hospi desk - scan a QR (Payment ID) and allot hostel rooms.

Run:   python app.py
Open:  https://<this-laptop-ip>:5000   (on any phone/laptop on the same Wi-Fi)
"""

import re

import pyodbc
from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from allocator import plan_gender

# ------------------------------------------------------------------ CONFIG
# Windows login to SQL Server on this laptop (same as SSMS "localhost").
CONN_STR = (
    "DRIVER={ODBC Driver 18 for SQL Server};"
    "SERVER=localhost;"
    "DATABASE=hospi;"
    "Trusted_Connection=yes;"
    "TrustServerCertificate=yes;"
)

# Hostels are filled in this order. Hostels not listed here are used last.
FILL_ORDER = {
    "Boys":  ["Hostel 16A", "Hostel 15A", "Hostel 4"],
    "Girls": ["Hostel 16C", "H10"],
}

# True = only allot rooms marked Cleaning = 1 and Lock Put = 1 in the Rooms table.
ONLY_READY_ROOMS = False

MEM_COLS = ["Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5"]
# ------------------------------------------------------------------------

app = Flask(__name__)

PAY_ID_RE = re.compile(r"pay_[A-Za-z0-9_.-]+", re.IGNORECASE)


def normalize_pid(raw):
    """The QR may hold the bare Payment ID, or a URL / JSON pass that contains it."""
    text = str(raw or "").strip()
    match = PAY_ID_RE.search(text)
    return match.group(0) if match else text


@app.errorhandler(Exception)
def json_errors(e):
    """Always answer /api/ calls with JSON, so the desk page never gets an
    empty or HTML body it cannot parse."""
    is_http = isinstance(e, HTTPException)
    code = (e.code if is_http else 500) or 500
    if not is_http:
        app.logger.exception("Unhandled error")
    if request.path.startswith("/api/"):
        return jsonify(ok=False, error=e.description if is_http else str(e)), code
    return e if is_http else ("Server error - see the terminal running app.py.", 500)


def get_conn():
    return pyodbc.connect(CONN_STR, autocommit=False)


def lock_for_allotment(cur):
    """Only one desk can allot at a time, so two desks never get the same bed.
    The lock is released automatically on commit/rollback."""
    cur.execute(
        "SET NOCOUNT ON; DECLARE @r INT; "
        "EXEC @r = sp_getapplock @Resource = 'hospi_allot', @LockMode = 'Exclusive', "
        "@LockOwner = 'Transaction', @LockTimeout = 15000; "
        "SELECT @r;"
    )
    result = cur.fetchone()[0]
    if result < 0:
        raise RuntimeError("Another desk is busy, please scan again.")


def find_booking(cur, pid):
    cur.execute(
        "SELECT [Payment ID], [Name], [Team Name], [Total Males], [Total Females] "
        "FROM Registrations WHERE [Payment ID] = ?", pid)
    row = cur.fetchone()
    if not row:
        return None
    return {"payment_id": row[0], "name": row[1], "team": row[2],
            "males": int(row[3] or 0), "females": int(row[4] or 0)}


def rooms_of(cur, pid):
    """Rooms where this Payment ID already has beds."""
    cond = " OR ".join(f"a.[{c}] = ?" for c in MEM_COLS)
    cur.execute(
        "SELECT a.[Hostel Name], a.[Room Number], r.[Hostel Type], r.[Capacity], r.[Password], "
        + ", ".join(f"a.[{c}]" for c in MEM_COLS) +
        " FROM Allocations a JOIN Rooms r "
        "ON r.[Hostel Name] = a.[Hostel Name] AND r.[Room Number] = a.[Room Number] "
        f"WHERE {cond} ORDER BY a.[Hostel Name], a.[Room Number]",
        *([pid] * len(MEM_COLS)))
    out = []
    for row in cur.fetchall():
        members = [m for m in row[5:] if m]
        out.append({"hostel": row[0], "room": row[1], "type": row[2], "cap": row[3],
                    "password": row[4], "members": members,
                    "mine": sum(1 for m in members if m == pid)})
    return out


def load_rooms(cur, gender):
    """All rooms of one gender with their current occupants."""
    sql = (
        "SELECT r.[Hostel Name], r.[Room Number], r.[Capacity], r.[Password], "
        + ", ".join(f"a.[{c}]" for c in MEM_COLS) +
        ", CASE WHEN a.[Hostel Name] IS NULL THEN 0 ELSE 1 END "
        "FROM Rooms r LEFT JOIN Allocations a "
        "ON a.[Hostel Name] = r.[Hostel Name] AND a.[Room Number] = r.[Room Number] "
        "WHERE r.[Hostel Type] = ?"
    )
    if ONLY_READY_ROOMS:
        sql += " AND r.[Cleaning] = 1 AND r.[Lock Put] = 1"
    cur.execute(sql, gender)
    order = FILL_ORDER.get(gender, [])
    rooms = []
    for row in cur.fetchall():
        members = list(row[4:9])
        used = sum(1 for m in members if m)
        cap = min(int(row[2]), len(MEM_COLS))
        rooms.append({
            "hostel": row[0], "room": int(row[1]), "cap": cap, "password": row[3],
            "members": members, "free": max(cap - used, 0), "has_row": bool(row[9]),
            "horder": order.index(row[0]) if row[0] in order else len(order),
        })
    return rooms


def write_room(cur, room, pid, count):
    """Put `count` beds for pid into the first empty Mem slots of the room."""
    members = list(room["members"])
    for i in range(len(members)):
        if count and not members[i]:
            members[i] = pid
            count -= 1
    if count:
        raise RuntimeError(f"Room {room['hostel']} {room['room']} has no space left.")
    if room["has_row"]:
        cur.execute(
            "UPDATE Allocations SET " + ", ".join(f"[{c}] = ?" for c in MEM_COLS) +
            " WHERE [Hostel Name] = ? AND [Room Number] = ?",
            *members, room["hostel"], room["room"])
    else:
        cur.execute(
            "INSERT INTO Allocations ([Hostel Name], [Room Number], "
            + ", ".join(f"[{c}]" for c in MEM_COLS) + ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            room["hostel"], room["room"], *members)
    room["members"] = members


def occupant_details(cur, room_list):
    """Add leader name / team for every Payment ID living in these rooms."""
    ids = sorted({m for r in room_list for m in r["members"]})
    info = {}
    if ids:
        cur.execute(
            "SELECT [Payment ID], [Name], [Team Name] FROM Registrations WHERE [Payment ID] IN ("
            + ",".join("?" * len(ids)) + ")", *ids)
        info = {r[0]: {"name": r[1], "team": r[2]} for r in cur.fetchall()}
    for r in room_list:
        counts = {}
        for m in r["members"]:
            counts[m] = counts.get(m, 0) + 1
        r["occupants"] = [{"payment_id": m, "beds": c, **info.get(m, {})}
                          for m, c in counts.items()]
    return room_list


def member_list(room_list, pid, males, females):
    """'Male 1 -> Hostel 16A, Room 101' lines for this group."""
    lines, n = [], {"Boys": 0, "Girls": 0}
    for r in sorted(room_list, key=lambda x: (x["type"] != "Boys", x["hostel"], x["room"])):
        for _ in range(r["mine"]):
            n[r["type"]] += 1
            label = ("Male " if r["type"] == "Boys" else "Female ") + str(n[r["type"]])
            lines.append({"member": label, "hostel": r["hostel"], "room": r["room"],
                          "password": r["password"]})
    return lines


@app.route("/")
def index():
    return render_template("index.html")


@app.post("/api/scan")
def scan():
    pid = normalize_pid((request.get_json(silent=True) or {}).get("payment_id", ""))
    if not pid:
        return jsonify(ok=False, error="No Payment ID in QR."), 400

    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        lock_for_allotment(cur)

        booking = find_booking(cur, pid)
        if not booking:
            conn.rollback()
            return jsonify(ok=False, error=f"Payment ID '{pid}' not found in Registrations.")

        # Already allotted? -> error + room details + who is in them
        existing = rooms_of(cur, pid)
        if existing:
            occupant_details(cur, existing)
            conn.rollback()
            return jsonify(ok=False, already=True,
                           error="This QR is ALREADY allotted. No new rooms given.",
                           booking=booking, rooms=existing,
                           members=member_list(existing, pid, booking["males"], booking["females"]))

        if booking["males"] + booking["females"] == 0:
            conn.rollback()
            return jsonify(ok=False, error="Booking has 0 males and 0 females.", booking=booking)

        # Plan boys and girls first; write nothing unless BOTH fit.
        plans = []
        for gender, n in (("Boys", booking["males"]), ("Girls", booking["females"])):
            if n == 0:
                continue
            p = plan_gender(load_rooms(cur, gender), n)
            if p is None:
                conn.rollback()
                return jsonify(ok=False, booking=booking,
                               error=f"Not enough free {gender.lower()} beds for {n} people. Nothing was allotted.")
            plans.append((gender, p))

        for gender, p in plans:
            for room, count in p:
                write_room(cur, room, pid, count)
        conn.commit()

        given = rooms_of(cur, pid)
        occupant_details(cur, given)
        return jsonify(ok=True, booking=booking, rooms=given,
                       members=member_list(given, pid, booking["males"], booking["females"]))
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        app.logger.exception("scan failed for %s", pid)
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.get("/api/stats")
def stats():
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        out = {}
        for gender in ("Boys", "Girls"):
            rooms = load_rooms(cur, gender)
            out[gender] = {"total_beds": sum(r["cap"] for r in rooms),
                           "free_beds": sum(r["free"] for r in rooms)}
        return jsonify(out)
    except Exception as e:
        app.logger.exception("stats failed")
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


if __name__ == "__main__":
    # HTTPS is needed so phone cameras are allowed to scan.
    # Browsers will warn "not secure" the first time: tap Advanced -> Proceed.
    app.run(host="0.0.0.0", port=5000, ssl_context="adhoc", threaded=True)
