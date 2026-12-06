"""
Techfest hospi desk - scan a QR (Payment ID) and allot hostel rooms.

Run locally:   DATABASE_URL=postgresql://... python app.py
Run on Render: gunicorn app:app
"""

import hashlib
import hmac
import json
import os
import random
import re
import secrets
import threading
import time
from datetime import datetime, timezone

import psycopg
try:
    from psycopg_pool import ConnectionPool
except ImportError:
    ConnectionPool = None
from flask import Flask, g, jsonify, redirect, render_template, request, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException

from allocator import plan_gender
import sheets_sync

# ------------------------------------------------------------------ CONFIG
# PostgreSQL connection string (set automatically by Render via DATABASE_URL).
DATABASE_URL = os.environ.get("DATABASE_URL", "")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# Hostels are filled in this order. Hostels not listed here are used last.
FILL_ORDER = {
    "Boys":  ["Hostel 16A", "Hostel 15A", "Hostel 4"],
    "Girls": ["Hostel 16C", "H10"],
}

# True = only allot rooms marked Cleaning = 1 and Lock Put = 1 in the Rooms table.
ONLY_READY_ROOMS = True

MEM_COLS = ["Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5"]
# ------------------------------------------------------------------------

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(
    (DATABASE_URL or "hospi-dev-secret-key").encode("utf-8")
).hexdigest()
DESK_PASSWORD = os.environ.get("DESK_PASSWORD", "techfest2026")

PUBLIC_PREFIXES = (
    "/desk/login",
    "/desk/logout",
    "/api/app/desk-login",
    "/api/public/",
    "/api/webhooks/",
    "/static/",
)
OPERATOR_TOKEN_MAX_AGE = 7 * 24 * 60 * 60
_rl_lock = threading.Lock()
_rl_buckets = {}  # (bucket, ip) -> [timestamps]
_revoked_tokens = set()


def _client_ip():
    fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    return fwd or request.remote_addr or "unknown"


def _is_rate_limited(bucket, max_hits, window_sec, record_hit=True):
    ip = _client_ip()
    now = time.monotonic()
    key = (bucket, ip)
    with _rl_lock:
        hits = [t for t in _rl_buckets.get(key, []) if (now - t) < window_sec]
        if len(hits) >= max_hits:
            _rl_buckets[key] = hits
            return True
        if record_hit:
            hits.append(now)
        _rl_buckets[key] = hits
    return False


def _token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="hospi-operator-v1")


def issue_operator_token():
    return _token_serializer().dumps({"role": "operator", "jti": secrets.token_hex(8)})


def verify_operator_token(token):
    if not token:
        return False
    try:
        data = _token_serializer().loads(token, max_age=OPERATOR_TOKEN_MAX_AGE)
        if not (isinstance(data, dict) and data.get("role") == "operator"):
            return False
        jti = data.get("jti")
        with _rl_lock:
            if jti and jti in _revoked_tokens:
                return False
        return True
    except (BadSignature, SignatureExpired):
        return False


def revoke_operator_token(token):
    if not token:
        return
    try:
        data = _token_serializer().loads(token, max_age=OPERATOR_TOKEN_MAX_AGE)
        jti = data.get("jti") if isinstance(data, dict) else None
        if jti:
            with _rl_lock:
                _revoked_tokens.add(jti)
    except (BadSignature, SignatureExpired):
        pass


def is_operator_authorized():
    if session.get("desk_auth"):
        return True
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return verify_operator_token(auth[7:].strip())
    return False


@app.before_request
def protect_desk_routes():
    """Require desk session or operator Bearer token for /desk and all desk/app APIs."""
    if request.method == "OPTIONS":
        return None
    path = request.path
    if path == "/" or path.startswith(PUBLIC_PREFIXES):
        return None
    if not is_operator_authorized():
        if path.startswith("/api/"):
            return jsonify(ok=False, error="Unauthorized. Please sign in with the desk password."), 401
        return redirect(url_for("desk_login"))
    return None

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


_db_pool = None
_db_pool_lock = threading.Lock()
_perf_indexes_ensured = False


class _PooledConn:
    """Wrap a psycopg_pool connection so existing conn.close() returns it to the pool."""
    def __init__(self, pool, conn):
        self._pool = pool
        self._conn = conn
        self._closed = False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def cursor(self, *args, **kwargs):
        return self._conn.cursor(*args, **kwargs)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def pipeline(self):
        return self._conn.pipeline()

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                self._conn.rollback()
            except Exception:
                pass
            self._pool.putconn(self._conn)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            try:
                self.rollback()
            except Exception:
                pass
        self.close()


def _get_pool():
    global _db_pool
    if ConnectionPool is None or not DATABASE_URL:
        return None
    if _db_pool is None:
        with _db_pool_lock:
            if _db_pool is None:
                _db_pool = ConnectionPool(
                    DATABASE_URL,
                    min_size=int(os.environ.get("DB_POOL_MIN", "1")),
                    max_size=int(os.environ.get("DB_POOL_MAX", "6")),
                    timeout=10,
                    kwargs={"autocommit": False, "connect_timeout": 10},
                )
    return _db_pool


def ensure_performance_indexes(cur):
    """Indexes are managed by migrate_performance_indexes.sql; never run DDL on request paths."""
    global _perf_indexes_ensured
    _perf_indexes_ensured = True


def _is_deadlock_error(exc):
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate in ("40P01", "40001"):
        return True
    cls_name = type(exc).__name__
    return cls_name in ("DeadlockDetected", "SerializationFailure") or "deadlock detected" in str(exc).lower()


def run_with_deadlock_retry(fn, max_attempts=3):
    """Run a fresh-connection transactional callback with bounded retry on PostgreSQL 40P01/40001."""
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            if not _is_deadlock_error(exc) or attempt + 1 >= max_attempts:
                raise
            app.logger.warning("Transient deadlock detected (attempt %s/%s); retrying with fresh transaction", attempt + 1, max_attempts)
            time.sleep(0.02 + random.random() * 0.06)


def run_endpoint_tx(fn, log_label, max_attempts=3):
    """Execute transactional endpoint with bounded deadlock retry and retryable HTTP 503 on exhaustion."""
    try:
        return run_with_deadlock_retry(fn, max_attempts=max_attempts)
    except Exception as exc:
        if _is_deadlock_error(exc):
            app.logger.error("%s exhausted deadlock retries: %s", log_label, exc)
            return jsonify(
                ok=False,
                retryable=True,
                error="Database is busy due to concurrent updates. Please retry.",
            ), 503
        app.logger.exception("%s failed", log_label)
        return jsonify(ok=False, error=f"Server error: {exc}"), 500


class _RequestTimer:
    """Lightweight stage timer attached to Flask `g` for structured latency logs."""
    def __init__(self, route):
        self.route = route
        self.req_id = (request.headers.get("X-Request-ID") or "").strip() or secrets.token_hex(4)
        self.t0 = time.perf_counter()
        self.last = self.t0
        self.stages = {}

    def mark(self, name):
        now = time.perf_counter()
        self.stages[name] = round((now - self.last) * 1000, 2)
        self.last = now

    def total_ms(self):
        return round((time.perf_counter() - self.t0) * 1000, 2)

    def log(self, status):
        total = self.total_ms()
        app.logger.info(
            "TIMING req=%s route=%s status=%s total_ms=%.2f stages=%s",
            self.req_id, self.route, status, total, json.dumps(self.stages),
        )
        return total


def get_conn():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is not set.")
    if "<region>" in DATABASE_URL or "[YOUR-PASSWORD]" in DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL still contains a placeholder (<region> or [YOUR-PASSWORD]). "
            "Copy the exact Session/Transaction Pooler URI from Supabase -> Connect -> Connection string."
        )
    pool = _get_pool()
    if pool is not None:
        return _PooledConn(pool, pool.getconn())
    return psycopg.connect(DATABASE_URL, autocommit=False, connect_timeout=10)


def refresh_from_sheet(max_age=0.0):
    """Fetch the latest Sheet into the DB before a room decision.

    max_age=0 -> always pull (allotment time). Display endpoints pass a few
    seconds so they stay live without hammering the Sheets API. A Sheet failure
    must never block allotting: we fall back to the DB as-is.
    """
    try:
        return sheets_sync.refresh_from_sheet(get_conn, max_age=max_age)
    except Exception:
        app.logger.exception("Sheet refresh failed")
        return {"synced": False, "reason": "Sheet refresh failed."}


def lock_for_allotment(cur):
    """Only one desk/request can allot or merge at a time, so two desks never
    get the same bed. The advisory lock is released automatically on commit/rollback."""
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")


_logs_table_ensured = False
_settings_table_ensured = False
_sync_state_ensured = False
_phase3_schema_ensured = False


def ensure_allotment_logs_table(cur):
    """Schema managed via migrate_runtime_tables.sql & migrate_allotment_history.sql; no runtime DDL."""
    global _logs_table_ensured
    _logs_table_ensured = True


def ensure_sync_state_table(cur):
    """Schema managed via migrate_outbox_and_sync_state.sql; no runtime DDL."""
    global _sync_state_ensured
    _sync_state_ensured = True


def ensure_phase3_schema(cur):
    """Schema managed via migrate_phase3_consistency.sql; no runtime DDL."""
    global _phase3_schema_ensured
    _phase3_schema_ensured = True


def get_allotments_version(cur):
    ensure_sync_state_table(cur)
    cur.execute("SELECT version FROM public.sync_state WHERE key = 'allotments'")
    row = cur.fetchone()
    return int(row[0]) if row else 1


def bump_allotments_version(cur):
    ensure_sync_state_table(cur)
    cur.execute(
        "UPDATE public.sync_state SET version = version + 1, updated_at = NOW() "
        "WHERE key = 'allotments'"
    )


def ensure_settings_table(cur):
    """Schema managed via migrate_runtime_tables.sql; no runtime DDL."""
    global _settings_table_ensured
    _settings_table_ensured = True


def get_app_settings(cur):
    """Return {'fill_order': {'Boys': [...], 'Girls': [...]}, 'only_ready_rooms': bool}."""
    ensure_settings_table(cur)
    cur.execute("SELECT key, value FROM public.app_settings WHERE key IN ('fill_order', 'only_ready_rooms')")
    rows = dict(cur.fetchall())

    fill_order = {
        "Boys": list(FILL_ORDER["Boys"]),
        "Girls": list(FILL_ORDER["Girls"]),
    }
    if "fill_order" in rows:
        try:
            parsed = json.loads(rows["fill_order"])
            if isinstance(parsed, dict):
                for g in ("Boys", "Girls"):
                    if isinstance(parsed.get(g), list):
                        fill_order[g] = [str(h).strip() for h in parsed[g] if str(h).strip()]
        except Exception:
            pass

    only_ready = ONLY_READY_ROOMS
    if "only_ready_rooms" in rows:
        only_ready = str(rows["only_ready_rooms"]).strip().lower() in ("1", "true", "yes")

    return {"fill_order": fill_order, "only_ready_rooms": only_ready}


def upsert_allotment_log(cur, booking, rooms, note=None):
    """Insert or update the allotment log entry for a leader Payment ID."""
    ensure_allotment_logs_table(cur)
    group_name = booking.get("team") or booking.get("name") or booking["payment_id"]
    rooms_summary = ", ".join(
        f"{r['hostel']} - {r['room']} ({r['mine']} {'bed' if r['mine'] == 1 else 'beds'})"
        for r in rooms
    )
    merged_json = json.dumps(booking.get("merged_members") or [])
    cur.execute(
        """
        INSERT INTO public.allotment_logs (
            payment_id, group_name, leader_name, email,
            total_males, total_females, merged_members, rooms_summary, note
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (payment_id) DO UPDATE SET
            group_name = EXCLUDED.group_name,
            leader_name = EXCLUDED.leader_name,
            email = EXCLUDED.email,
            total_males = EXCLUDED.total_males,
            total_females = EXCLUDED.total_females,
            merged_members = EXCLUDED.merged_members,
            rooms_summary = EXCLUDED.rooms_summary,
            note = COALESCE(EXCLUDED.note, public.allotment_logs.note),
            updated_at = NOW()
        """,
        (
            booking["payment_id"],
            group_name,
            booking.get("name") or "",
            booking.get("email") or "",
            int(booking.get("males") or 0),
            int(booking.get("females") or 0),
            merged_json,
            rooms_summary,
            note,
        ),
    )
    cur.execute(
        """
        INSERT INTO public.allotment_history (payment_id, action, rooms_summary, note)
        VALUES (%s, %s, %s, %s)
        """,
        (booking["payment_id"], "update", rooms_summary, note),
    )


def _build_booking(cur, row):
    pid = row[0]
    own_m = int(row[4] or 0)
    own_f = int(row[5] or 0)
    merged_into_pid = row[6]

    merged_into = None
    if merged_into_pid:
        cur.execute(
            'SELECT "Payment ID", "Name", "Team Name" FROM Registrations WHERE "Payment ID" = %s',
            (merged_into_pid,),
        )
        lrow = cur.fetchone()
        merged_into = {
            "payment_id": merged_into_pid,
            "name": lrow[1] if lrow else "",
            "team": lrow[2] if lrow else None,
        }

    cur.execute(
        'SELECT "Payment ID", "Name", "Team Name", "Total Males", "Total Females" '
        'FROM Registrations WHERE "Merged Into" = %s ORDER BY "Payment ID"',
        (pid,),
    )
    merged_members = []
    extra_m, extra_f = 0, 0
    for mrow in cur.fetchall():
        mm = int(mrow[3] or 0)
        mf = int(mrow[4] or 0)
        extra_m += mm
        extra_f += mf
        merged_members.append({
            "payment_id": mrow[0],
            "name": mrow[1],
            "team": mrow[2],
            "males": mm,
            "females": mf,
        })

    return {
        "payment_id": pid,
        "name": row[1],
        "team": row[2],
        "email": row[3],
        "own_males": own_m,
        "own_females": own_f,
        "males": own_m + extra_m,
        "females": own_f + extra_f,
        "locked": bool(merged_into_pid),
        "merged_into": merged_into,
        "merged_members": merged_members,
    }


def find_booking(cur, pid):
    cur.execute(
        'SELECT "Payment ID", "Name", "Team Name", "Email", "Total Males", "Total Females", "Merged Into" '
        'FROM Registrations WHERE "Payment ID" = %s', (pid,))
    row = cur.fetchone()
    return _build_booking(cur, row) if row else None


def find_booking_by_email(cur, email):
    cur.execute(
        'SELECT "Payment ID", "Name", "Team Name", "Email", "Total Males", "Total Females", "Merged Into" '
        'FROM Registrations WHERE LOWER(BTRIM("Email")) = LOWER(%s)', (email.strip(),))
    row = cur.fetchone()
    return _build_booking(cur, row) if row else None


def group_pids_of(cur, pid):
    """Return [pid, ...merged_member_pids] for a leader Payment ID."""
    cur.execute('SELECT "Payment ID" FROM Registrations WHERE "Merged Into" = %s ORDER BY "Payment ID"', (pid,))
    return [pid] + [r[0] for r in cur.fetchall()]


def rooms_of(cur, pid):
    """Rooms where this Payment ID (or any merged member under it) already has beds."""
    pids = group_pids_of(cur, pid)
    cond = " OR ".join(f'a."{c}" = ANY(%s)' for c in MEM_COLS)
    cur.execute(
        'SELECT a."Hostel Name", a."Room Number", r."Hostel Type", r."Capacity", r."Password", '
        + ", ".join(f'a."{c}"' for c in MEM_COLS) +
        ' FROM Allocations a JOIN Rooms r '
        'ON r."Hostel Name" = a."Hostel Name" AND r."Room Number" = a."Room Number" '
        f'WHERE {cond} ORDER BY a."Hostel Name", a."Room Number"',
        tuple([pids] * len(MEM_COLS)))
    pid_set = set(pids)
    out = []
    for row in cur.fetchall():
        members = [m for m in row[5:] if m]
        out.append({"hostel": row[0], "room": row[1], "type": row[2], "cap": row[3],
                    "password": row[4], "members": members,
                    "mine": sum(1 for m in members if m in pid_set)})
    return out


def write_group_plan(cur, plan, booking, gender):
    """Distribute planned beds across the leader and each merged group using each group's own Payment ID."""
    key = "males" if gender == "Boys" else "females"
    own_key = "own_males" if gender == "Boys" else "own_females"
    shares = []
    if booking.get(own_key, 0) > 0:
        shares.append([booking["payment_id"], booking[own_key]])
    for m in booking.get("merged_members") or []:
        if m.get(key, 0) > 0:
            shares.append([m["payment_id"], m[key]])

    share_idx = 0
    for room, count in plan:
        remaining = count
        while remaining > 0 and share_idx < len(shares):
            spid, srem = shares[share_idx]
            take = min(remaining, srem)
            write_room(cur, room, spid, take)
            remaining -= take
            shares[share_idx][1] -= take
            if shares[share_idx][1] == 0:
                share_idx += 1
        if remaining > 0:
            write_room(cur, room, booking["payment_id"], remaining)


def load_rooms(cur, gender):
    """All rooms of one gender with their current occupants, ordered by Fill Order."""
    only_ready = ONLY_READY_ROOMS
    order = FILL_ORDER.get(gender, [])
    try:
        settings = get_app_settings(cur)
        only_ready = settings["only_ready_rooms"]
        order = settings["fill_order"].get(gender, [])
    except Exception:
        pass

    sql = (
        'SELECT r."Hostel Name", r."Room Number", r."Capacity", r."Password", '
        + ", ".join(f'a."{c}"' for c in MEM_COLS) +
        ', CASE WHEN a."Hostel Name" IS NULL THEN 0 ELSE 1 END, '
        'r."Cleaning", r."Lock Put", r."Bed" '
        'FROM Rooms r LEFT JOIN Allocations a '
        'ON a."Hostel Name" = r."Hostel Name" AND a."Room Number" = r."Room Number" '
        'WHERE r."Hostel Type" = %s'
    )
    if only_ready:
        sql += (
            ' AND r."Cleaning" = TRUE AND r."Lock Put" = TRUE '
            'AND COALESCE(r."Bed", r."Capacity") >= r."Capacity" '
            'AND COALESCE(r."edit_frozen", FALSE) = FALSE'
        )
    cur.execute(sql, (gender,))
    rooms = []
    for row in cur.fetchall():
        members = list(row[4:9])
        used = sum(1 for m in members if m)
        bed_val = int(row[12]) if row[12] is not None else int(row[2])
        cap = max(0, min(int(row[2]), bed_val, len(MEM_COLS)))
        rooms.append({
            "hostel": row[0], "room": int(row[1]), "cap": cap, "password": row[3],
            "members": members, "free": max(cap - used, 0), "has_row": bool(row[9]),
            "cleaning": bool(row[10]), "lock_put": bool(row[11]),
            "horder": order.index(row[0]) if row[0] in order else len(order),
        })
    return rooms


def write_room(cur, room, pid, count):
    """Put `count` beds for pid into the first empty Mem slots of the room."""
    orig_count = count
    members = list(room["members"])
    for i in range(len(members)):
        if count and not members[i]:
            members[i] = pid
            count -= 1
    if count:
        raise RuntimeError(f"Room {room['hostel']} {room['room']} has no space left.")
    cur.execute(
        'INSERT INTO Allocations ("Hostel Name", "Room Number", '
        + ", ".join(f'"{c}"' for c in MEM_COLS) +
        ') VALUES (%s, %s, %s, %s, %s, %s, %s) '
        'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
        + ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in MEM_COLS),
        (room["hostel"], room["room"], *members),
    )
    room["has_row"] = True
    room["members"] = members
    if "free" in room:
        room["free"] = max(room["free"] - orig_count, 0)


def occupant_details(cur, room_list):
    """Add leader name / team for every Payment ID living in these rooms."""
    ids = sorted({m for r in room_list for m in r["members"] if m})
    info = {}
    if ids:
        cur.execute(
            'SELECT "Payment ID", "Name", "Team Name" FROM Registrations WHERE "Payment ID" = ANY(%s)',
            (ids,))
        info = {r[0]: {"name": r[1], "team": r[2]} for r in cur.fetchall()}
    for r in room_list:
        counts = {}
        for m in r["members"]:
            if m:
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
def public_home():
    return render_template("public.html")


@app.route("/desk")
def index():
    return render_template("index.html")


@app.route("/desk/login", methods=["GET", "POST"])
def desk_login():
    if session.get("desk_auth"):
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        if _is_rate_limited("desk_login", max_hits=5, window_sec=300, record_hit=False):
            return render_template("login.html", error="Too many failed attempts. Try again in 5 minutes."), 429
        pwd = request.form.get("password", "")
        if secrets.compare_digest(pwd, DESK_PASSWORD):
            session["desk_auth"] = True
            return redirect(url_for("index"))
        _is_rate_limited("desk_login", max_hits=5, window_sec=300, record_hit=True)
        error = "Incorrect desk password."
    return render_template("login.html", error=error)


@app.route("/desk/logout", methods=["GET", "POST"])
def desk_logout():
    session.pop("desk_auth", None)
    return redirect(url_for("desk_login"))


@app.post("/api/public/my-room")
def public_my_room():
    """Public lookup by Email or Payment ID: returns ONLY that user's hostel, room, and password."""
    if _is_rate_limited("public_lookup", max_hits=20, window_sec=60, record_hit=True):
        return jsonify(ok=False, error="Too many lookup requests. Please wait a minute."), 429
    body = request.get_json(silent=True) or {}
    query = str(body.get("query", "")).strip()
    if not query:
        return jsonify(ok=False, error="Please enter your registered Email or Payment ID."), 400

    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        if "@" in query:
            booking = find_booking_by_email(cur, query)
        else:
            booking = find_booking(cur, normalize_pid(query))
        if not booking:
            return jsonify(ok=False, error="No registration found for that Email / Payment ID."), 404

        check_pid = booking["merged_into"]["payment_id"] if booking["locked"] else booking["payment_id"]
        given = rooms_of(cur, check_pid)
        allotted = bool(given)
        members = []
        if allotted:
            leader_booking = find_booking(cur, check_pid) if check_pid != booking["payment_id"] else booking
            members = member_list(given, check_pid, leader_booking["males"], leader_booking["females"])

        return jsonify(
            ok=True,
            allotted=allotted,
            booking={
                "payment_id": booking["payment_id"],
                "name": booking["name"],
                "team": booking["team"],
                "males": booking["males"],
                "females": booking["females"],
                "locked": booking["locked"],
                "merged_into": booking["merged_into"],
            },
            members=members,
        )
    except Exception as e:
        app.logger.exception("public_my_room failed for %s", query)
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.post("/api/scan")
def scan():
    timer = _RequestTimer("scan")
    pid = normalize_pid((request.get_json(silent=True) or {}).get("payment_id", ""))
    if not pid:
        return jsonify(ok=False, error="No Payment ID in QR."), 400

    # Fail-closed Room eligibility validation (Bed/Capacity/Cleaning/Lock) before locking, capped at 1.5s.
    val_res = sheets_sync.validate_rooms_from_sheet(get_conn, max_age=0.5, total_timeout=1.5)
    timer.mark("sheet_val")
    if not val_res.get("ok", True):
        timer.log(503)
        return jsonify(ok=False, retryable=True, error=val_res.get("error") or "Cannot verify room status with Google Sheets."), 503

    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            timer.mark("db_conn")
            lock_for_allotment(cur)
            timer.mark("lock_wait")

            booking = find_booking(cur, pid)
            timer.mark("lookup")
            if not booking:
                conn.rollback()
                return jsonify(ok=False, error=f"Payment ID '{pid}' not found in Registrations.")

            if booking["locked"]:
                leader = booking["merged_into"]
                conn.rollback()
                return jsonify(
                    ok=False, locked=True, booking=booking,
                    error=f"This QR is LOCKED (merged into {leader['payment_id']} - {leader['name']}). "
                          f"Scan {leader['payment_id']} instead.",
                )

            # Already allotted? -> error + room details + who is in them
            existing = rooms_of(cur, pid)
            if existing:
                occupant_details(cur, existing)
                conn.rollback()
                return jsonify(ok=False, already=True,
                               error="This QR is ALREADY allotted. No new rooms given.",
                               booking=booking, rooms=existing,
                               members=member_list(existing, pid, booking["males"], booking["females"]))

            if booking["own_males"] < 0 or booking["own_females"] < 0 or any(
                m["males"] < 0 or m["females"] < 0 for m in booking.get("merged_members") or []
            ):
                conn.rollback()
                return jsonify(ok=False, error="Invalid registration: negative participant count is not allowed.", booking=booking), 400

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
                write_group_plan(cur, p, booking, gender)
            given = rooms_of(cur, pid)
            upsert_allotment_log(cur, booking, given)
            bump_allotments_version(cur)
            if sheets_sync.is_configured():
                sheets_sync.enqueue_outbox_batch(cur, [("allocations", None), ("allotted_rooms", None)])
            timer.mark("db_write")
            conn.commit()
            timer.mark("commit")
            timer.log(200)

            sheets_sync.wake_outbox_worker(get_conn)

            occupant_details(cur, given)
            return jsonify(ok=True, booking=booking, rooms=given,
                           members=member_list(given, pid, booking["males"], booking["females"]))
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return run_endpoint_tx(_tx, f"scan({pid})")


@app.get("/api/stats")
def stats():
    sheets_sync.pull_sheet_to_db(get_conn)
    sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False, min_interval=4.0)
    sheets_sync.load_persisted_retries(get_conn)
    if sheets_sync.is_configured():
        sheets_sync.wake_outbox_worker(get_conn)
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        ensure_performance_indexes(cur)
        only_ready = ONLY_READY_ROOMS
        try:
            only_ready = get_app_settings(cur)["only_ready_rooms"]
        except Exception:
            pass
        where_ready = (
            ' AND r."Cleaning" = TRUE AND r."Lock Put" = TRUE '
            'AND COALESCE(r."Bed", r."Capacity") >= r."Capacity" '
            'AND COALESCE(r."edit_frozen", FALSE) = FALSE'
            if only_ready else ""
        )
        cap_expr = (
            'CASE WHEN r."Capacity" <= COALESCE(r."Bed", r."Capacity") AND r."Capacity" <= 5 '
            'THEN (CASE WHEN r."Capacity" < 0 THEN 0 ELSE r."Capacity" END) '
            'WHEN COALESCE(r."Bed", r."Capacity") <= 5 '
            'THEN (CASE WHEN COALESCE(r."Bed", r."Capacity") < 0 THEN 0 ELSE COALESCE(r."Bed", r."Capacity") END) '
            'ELSE 5 END'
        )
        used_expr = (
            '(CASE WHEN a."Mem 1" IS NOT NULL AND a."Mem 1" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 2" IS NOT NULL AND a."Mem 2" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 3" IS NOT NULL AND a."Mem 3" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 4" IS NOT NULL AND a."Mem 4" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 5" IS NOT NULL AND a."Mem 5" <> \'\' THEN 1 ELSE 0 END)'
        )
        cur.execute(
            f'SELECT htype, COALESCE(SUM(eff_cap), 0), COALESCE(SUM(CASE WHEN eff_cap > used_cnt THEN eff_cap - used_cnt ELSE 0 END), 0) '
            f'FROM (SELECT r."Hostel Type" AS htype, ({cap_expr}) AS eff_cap, ({used_expr}) AS used_cnt '
            f'FROM Rooms r LEFT JOIN Allocations a '
            f'ON a."Hostel Name" = r."Hostel Name" AND a."Room Number" = r."Room Number" '
            f'WHERE r."Hostel Type" IN (\'Boys\', \'Girls\'){where_ready}) sub '
            f'GROUP BY htype'
        )
        out = {"Boys": {"total_beds": 0, "free_beds": 0}, "Girls": {"total_beds": 0, "free_beds": 0}}
        for htype, total_beds, free_beds in cur.fetchall():
            out[htype] = {"total_beds": int(total_beds or 0), "free_beds": int(free_beds or 0)}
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


@app.before_request
def handle_api_preflight():
    if request.method == "OPTIONS" and request.path.startswith("/api/"):
        return ("", 204)


@app.after_request
def add_app_cors(resp):
    """Allow mobile app / WebView builds to call /api/* endpoints and attach timing headers."""
    if request.path.startswith("/api/"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Request-ID, If-None-Match"
        resp.headers["Access-Control-Expose-Headers"] = "X-Request-ID, X-Response-Time-Ms, ETag"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    timer = getattr(g, "req_timer", None)
    if timer is not None:
        resp.headers["X-Request-ID"] = timer.req_id
        resp.headers["X-Response-Time-Ms"] = str(timer.total_ms())
    return resp


@app.route("/api/app/desk-login", methods=["POST", "OPTIONS"])
def app_desk_login():
    """Authenticate an operator from the mobile app and issue a signed Bearer token."""
    if request.method == "OPTIONS":
        return ("", 204)
    if _is_rate_limited("app_desk_login", max_hits=5, window_sec=300, record_hit=False):
        return jsonify(ok=False, error="Too many failed login attempts. Try again in 5 minutes."), 429
    body = request.get_json(silent=True) or {}
    password = str(body.get("password") or "")
    if not secrets.compare_digest(password, DESK_PASSWORD):
        _is_rate_limited("app_desk_login", max_hits=5, window_sec=300, record_hit=True)
        return jsonify(ok=False, error="Incorrect desk password."), 401
    return jsonify(ok=True, token=issue_operator_token())


@app.route("/api/app/desk-logout", methods=["POST", "OPTIONS"])
def app_desk_logout():
    """Revoke the current operator Bearer token."""
    if request.method == "OPTIONS":
        return ("", 204)
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        revoke_operator_token(auth[7:].strip())
    return jsonify(ok=True)


def _app_booking_payload(cur, booking):
    """Return full app status for a booking (QR payload, group info, and allotment if done)."""
    pid = booking["payment_id"]
    # If this user was merged into a leader, check if the leader's group has been allotted.
    check_pid = booking["merged_into"]["payment_id"] if booking["locked"] else pid
    given = rooms_of(cur, check_pid)
    allotted = bool(given)
    members = []
    if allotted:
        occupant_details(cur, given)
        leader_booking = find_booking(cur, check_pid) if check_pid != pid else booking
        members = member_list(given, check_pid, leader_booking["males"], leader_booking["females"])
    return jsonify(ok=True, booking=booking, allotted=allotted, rooms=given, members=members)


@app.route("/api/app/login", methods=["POST", "OPTIONS"])
def app_login():
    if request.method == "OPTIONS":
        return ("", 204)
    email = str((request.get_json(silent=True) or {}).get("email", "")).strip()
    if not email:
        return jsonify(ok=False, error="Email is required."), 400

    conn = None
    try:
        sheets_sync.pull_sheet_to_db(get_conn)
        sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False, min_interval=4.0)
        conn = get_conn()
        cur = conn.cursor()
        booking = find_booking_by_email(cur, email)
        if not booking:
            return jsonify(ok=False, error=f"No registration found for '{email}'."), 404
        cur.execute(
            'UPDATE Registrations SET "QR Generated" = \'Yes\' '
            'WHERE "Payment ID" = %s AND COALESCE("QR Generated", \'\') <> \'Yes\'',
            (booking["payment_id"],),
        )
        if cur.rowcount > 0:
            if sheets_sync.is_configured():
                sheets_sync.enqueue_outbox(cur, "registrations", [booking["payment_id"]])
            conn.commit()
            sheets_sync.wake_outbox_worker(get_conn)
        return _app_booking_payload(cur, booking)
    except Exception as e:
        app.logger.exception("app_login failed for %s", email)
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.route("/api/app/status/<raw_pid>", methods=["GET", "OPTIONS"])
def app_status(raw_pid):
    if request.method == "OPTIONS":
        return ("", 204)
    pid = normalize_pid(raw_pid)
    if not pid:
        return jsonify(ok=False, error="Payment ID is required."), 400

    conn = None
    try:
        sheets_sync.pull_sheet_to_db(get_conn)
        sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False, min_interval=4.0)
        conn = get_conn()
        cur = conn.cursor()
        booking = find_booking(cur, pid)
        if not booking:
            return jsonify(ok=False, error=f"Payment ID '{pid}' not found."), 404
        return _app_booking_payload(cur, booking)
    except Exception as e:
        app.logger.exception("app_status failed for %s", pid)
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.route("/api/app/merge", methods=["POST", "OPTIONS"])
def app_merge():
    if request.method == "OPTIONS":
        return ("", 204)
    body = request.get_json(silent=True) or {}
    leader_pid = normalize_pid(body.get("leader_payment_id", ""))
    member_pid = normalize_pid(body.get("member_payment_id", ""))
    if not leader_pid or not member_pid:
        return jsonify(ok=False, error="Both leader_payment_id and member_payment_id are required."), 400
    if leader_pid == member_pid:
        return jsonify(ok=False, error="You cannot scan your own QR to merge."), 400

    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            lock_for_allotment(cur)

            leader = find_booking(cur, leader_pid)
            if not leader:
                conn.rollback()
                return jsonify(ok=False, error=f"Your Payment ID '{leader_pid}' was not found."), 404
            if leader["locked"]:
                conn.rollback()
                return jsonify(
                    ok=False,
                    error=f"Your QR is already locked (merged into {leader['merged_into']['payment_id']}). "
                          "Only an unlocked group leader can add friends.",
                ), 400
            if rooms_of(cur, leader_pid):
                conn.rollback()
                return jsonify(ok=False, error="Your group is already allotted rooms; cannot add more members."), 400

            member = find_booking(cur, member_pid)
            if not member:
                conn.rollback()
                return jsonify(ok=False, error=f"Scanned QR '{member_pid}' not found in Registrations."), 404
            if member["locked"]:
                conn.rollback()
                return jsonify(
                    ok=False,
                    error=f"QR '{member_pid}' is already locked (merged into {member['merged_into']['payment_id']}).",
                ), 400
            if rooms_of(cur, member_pid):
                conn.rollback()
                return jsonify(ok=False, error=f"QR '{member_pid}' is already allotted rooms and cannot be merged."), 400

            # Lock the friend's QR (and any sub-members they previously absorbed) under leader_pid.
            cur.execute(
                'UPDATE Registrations SET "Merged Into" = %s '
                'WHERE "Payment ID" = %s OR "Merged Into" = %s '
                'RETURNING "Payment ID"',
                (leader_pid, member_pid, member_pid),
            )
            affected_pids = [r[0] for r in cur.fetchall()]
            bump_allotments_version(cur)
            if affected_pids and sheets_sync.is_configured():
                sheets_sync.enqueue_outbox(cur, "registrations", affected_pids)
            conn.commit()
            sheets_sync.wake_outbox_worker(get_conn)

            updated_leader = find_booking(cur, leader_pid)
            return jsonify(ok=True, booking=updated_leader,
                           message=f"{member['name']} ({member_pid}) joined your group.")
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return run_endpoint_tx(_tx, f"app_merge({leader_pid}<-{member_pid})")


def _resolve_booking_by_input(cur, item):
    """Find a booking from a QR payload, payment_id, email, or {payment_id/code/email/query}."""
    if isinstance(item, dict):
        email = str(item.get("email") or "").strip()
        raw_code = str(item.get("payment_id") or item.get("code") or "").strip()
        query = str(item.get("query") or "").strip()
        if raw_code:
            pid = normalize_pid(raw_code)
            return find_booking(cur, pid), pid
        if email:
            return find_booking_by_email(cur, email), email
        item = query
    text = str(item or "").strip()
    if not text:
        return None, ""
    if "@" in text and not PAY_ID_RE.search(text):
        return find_booking_by_email(cur, text), text
    pid = normalize_pid(text)
    return find_booking(cur, pid), pid


@app.route("/api/app/lookup", methods=["POST", "OPTIONS"])
def app_lookup():
    if request.method == "OPTIONS":
        return ("", 204)
    timer = _RequestTimer("app_lookup")
    g.req_timer = timer
    body = request.get_json(silent=True) or {}
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        timer.mark("db_conn")
        booking, ident = _resolve_booking_by_input(cur, body)
        timer.mark("lookup")
        if not ident:
            timer.log(400)
            return jsonify(ok=False, error="Provide a QR / Payment ID or email."), 400
        if not booking:
            timer.log(404)
            return jsonify(ok=False, error=f"No registration found for '{ident}'."), 404
        resp = _app_booking_payload(cur, booking)
        timer.mark("payload")
        timer.log(200)
        return resp
    except Exception as e:
        app.logger.exception("app_lookup failed")
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.route("/api/app/allot", methods=["POST", "OPTIONS"])
def app_allot():
    """Allot rooms for a leader (by QR/Payment ID or email) + optional extra groups to merge."""
    if request.method == "OPTIONS":
        return ("", 204)
    timer = _RequestTimer("app_allot")
    g.req_timer = timer
    body = request.get_json(silent=True) or {}
    leader_input = body.get("leader") or {
        "payment_id": body.get("leader_payment_id") or body.get("code") or "",
        "email": body.get("leader_email") or "",
        "query": body.get("query") or "",
    }
    members_input = body.get("members") or []
    note = str(body.get("note") or "").strip() or None

    # Fail-closed Room eligibility validation (Bed/Capacity/Cleaning/Lock) before locking, capped at 1.5s.
    val_res = sheets_sync.validate_rooms_from_sheet(get_conn, max_age=0.5, total_timeout=1.5)
    timer.mark("sheet_val")
    if not val_res.get("ok", True):
        timer.log(503)
        return jsonify(ok=False, retryable=True, error=val_res.get("error") or "Cannot verify room status with Google Sheets."), 503

    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            timer.mark("db_conn")
            lock_for_allotment(cur)
            timer.mark("lock_wait")

            leader, leader_ident = _resolve_booking_by_input(cur, leader_input)
            if not leader_ident:
                conn.rollback()
                return jsonify(ok=False, error="Leader QR / Payment ID or email is required."), 400
            if not leader:
                conn.rollback()
                return jsonify(ok=False, error=f"Leader '{leader_ident}' not found in Registrations."), 404
            if leader["locked"]:
                l_info = leader["merged_into"]
                l_rooms = rooms_of(cur, l_info["payment_id"])
                conn.rollback()
                msg = (
                    f"Already booked & allotted with leader {l_info['payment_id']} ({l_info['name']})."
                    if l_rooms
                    else f"Already merged with leader {l_info['payment_id']} ({l_info['name']}). Scan the leader QR instead."
                )
                return jsonify(ok=False, locked=True, booking=leader, rooms=l_rooms, error=msg), 400

            leader_pid = leader["payment_id"]
            existing = rooms_of(cur, leader_pid)
            if existing:
                occupant_details(cur, existing)
                conn.rollback()
                return jsonify(
                    ok=False, already=True, booking=leader, rooms=existing,
                    members=member_list(existing, leader_pid, leader["males"], leader["females"]),
                    error=f"Leader '{leader_pid}' is ALREADY allotted rooms.",
                ), 409

            # Merge any additional groups scanned/added by QR or email
            affected_pids = []
            seen_pids = {leader_pid}
            for item in members_input:
                member, m_ident = _resolve_booking_by_input(cur, item)
                if not m_ident:
                    continue
                if not member:
                    conn.rollback()
                    return jsonify(ok=False, error=f"Group member '{m_ident}' not found in Registrations."), 404
                m_pid = member["payment_id"]
                if m_pid in seen_pids:
                    continue
                seen_pids.add(m_pid)
                if member["locked"]:
                    if member["merged_into"]["payment_id"] == leader_pid:
                        continue
                    conn.rollback()
                    return jsonify(
                        ok=False,
                        error=f"'{m_pid}' ({member['name']}) is already merged into {member['merged_into']['payment_id']}.",
                    ), 400
                if rooms_of(cur, m_pid):
                    conn.rollback()
                    return jsonify(
                        ok=False,
                        error=f"'{m_pid}' ({member['name']}) is already allotted rooms and cannot be added.",
                    ), 400
                cur.execute(
                    'UPDATE Registrations SET "Merged Into" = %s '
                    'WHERE "Payment ID" = %s OR "Merged Into" = %s '
                    'RETURNING "Payment ID"',
                    (leader_pid, m_pid, m_pid),
                )
                affected_pids.extend(r[0] for r in cur.fetchall())

            # Reload leader booking so males/females include newly merged members
            booking = find_booking(cur, leader_pid)
            timer.mark("lookup_merge")
            if booking["own_males"] < 0 or booking["own_females"] < 0 or any(
                m["males"] < 0 or m["females"] < 0 for m in booking.get("merged_members") or []
            ):
                conn.rollback()
                timer.log(400)
                return jsonify(ok=False, error="Invalid registration: negative participant count is not allowed.", booking=booking), 400
            if booking["males"] + booking["females"] == 0:
                conn.rollback()
                timer.log(400)
                return jsonify(ok=False, error="Booking has 0 males and 0 females.", booking=booking), 400

            plans = []
            for gender, n in (("Boys", booking["males"]), ("Girls", booking["females"])):
                if n == 0:
                    continue
                p = plan_gender(load_rooms(cur, gender), n)
                if p is None:
                    conn.rollback()
                    timer.log(400)
                    return jsonify(
                        ok=False, booking=booking,
                        error=f"Not enough free {gender.lower()} beds for {n} people. Nothing was allotted.",
                    ), 400
                plans.append((gender, p))
            timer.mark("rooms_algo")

            for gender, p in plans:
                write_group_plan(cur, p, booking, gender)

            given = rooms_of(cur, leader_pid)
            occupant_details(cur, given)
            upsert_allotment_log(cur, booking, given, note=note)
            bump_allotments_version(cur)
            if sheets_sync.is_configured():
                outbox_jobs = []
                if affected_pids:
                    outbox_jobs.append(("registrations", affected_pids))
                outbox_jobs.append(("allocations", None))
                outbox_jobs.append(("allotted_rooms", None))
                sheets_sync.enqueue_outbox_batch(cur, outbox_jobs)
            timer.mark("db_write")
            conn.commit()
            timer.mark("commit")

            sheets_sync.wake_outbox_worker(get_conn)
            timer.mark("response_prep")
            timer.log(200)
            return jsonify(
                ok=True,
                booking=booking,
                rooms=given,
                members=member_list(given, leader_pid, booking["males"], booking["females"]),
                request_id=timer.req_id,
                timing_ms=timer.total_ms(),
            )
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return run_endpoint_tx(_tx, "app_allot")


def _iso_utc(val):
    if not val:
        return None
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    s = str(val).strip()
    if not s:
        return None
    if s.endswith("Z") or "+" in s[10:] or "-" in s[10:]:
        return s
    return s.replace(" ", "T") + "Z"


@app.get("/api/allotments")
def list_allotments():
    """Return all currently allotted groups with group name, email, rooms, and timestamps."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        ensure_allotment_logs_table(cur)
        ver = get_allotments_version(cur)
        etag = f'"v{ver}"'
        if request.headers.get("If-None-Match") == etag:
            conn.commit()
            return ("", 304, {"ETag": etag, "Cache-Control": "no-cache"})

        cur.execute(
            'SELECT "Payment ID", "Merged Into" FROM Registrations WHERE "Merged Into" IS NOT NULL'
        )
        parent_map = {r[0]: r[1] for r in cur.fetchall() if r[1]}

        cur.execute(
            'SELECT a."Hostel Name", a."Room Number", r."Hostel Type", r."Capacity", r."Password", '
            + ", ".join(f'a."{c}"' for c in MEM_COLS) +
            ' FROM Allocations a JOIN Rooms r '
            'ON r."Hostel Name" = a."Hostel Name" AND r."Room Number" = a."Room Number" '
            'ORDER BY a."Hostel Name", a."Room Number"'
        )
        rooms_by_pid = {}
        for row in cur.fetchall():
            members = [m for m in row[5:] if m]
            counts = {}
            for m in members:
                root_pid = parent_map.get(m, m)
                counts[root_pid] = counts.get(root_pid, 0) + 1
            for pid, beds in counts.items():
                rooms_by_pid.setdefault(pid, []).append({
                    "hostel": row[0],
                    "room": int(row[1]),
                    "type": row[2],
                    "cap": int(row[3]),
                    "password": row[4],
                    "members": members,
                    "mine": beds,
                })

        if not rooms_by_pid:
            return jsonify(ok=True, allotments=[])

        pids = sorted(rooms_by_pid.keys())
        cur.execute(
            'SELECT payment_id, note, allotted_at, updated_at '
            'FROM public.allotment_logs WHERE payment_id = ANY(%s)',
            (pids,),
        )
        logs_map = {
            r[0]: {
                "note": r[1] or "",
                "allotted_at": _iso_utc(r[2]),
                "updated_at": _iso_utc(r[3]),
            }
            for r in cur.fetchall()
        }

        cur.execute(
            'SELECT "Payment ID", "Name", "Team Name", "Email", "Total Males", "Total Females" '
            'FROM Registrations WHERE "Payment ID" = ANY(%s)',
            (pids,),
        )
        reg_map = {r[0]: r for r in cur.fetchall()}

        cur.execute(
            'SELECT "Merged Into", "Payment ID", "Name", "Team Name", "Total Males", "Total Females" '
            'FROM Registrations WHERE "Merged Into" = ANY(%s) ORDER BY "Payment ID"',
            (pids,),
        )
        merged_map = {}
        for mrow in cur.fetchall():
            merged_map.setdefault(mrow[0], []).append({
                "payment_id": mrow[1],
                "name": mrow[2],
                "team": mrow[3],
                "males": int(mrow[4] or 0),
                "females": int(mrow[5] or 0),
            })

        out = []
        for pid in pids:
            r = reg_map.get(pid)
            if not r:
                continue
            mm_list = merged_map.get(pid, [])
            males = int(r[4] or 0) + sum(m["males"] for m in mm_list)
            females = int(r[5] or 0) + sum(m["females"] for m in mm_list)
            rlist = rooms_by_pid[pid]
            linfo = logs_map.get(pid, {})
            out.append({
                "payment_id": pid,
                "group_name": r[2] or r[1] or pid,
                "leader_name": r[1] or "",
                "email": r[3] or "",
                "males": males,
                "females": females,
                "total_people": males + females,
                "merged_members": mm_list,
                "rooms": rlist,
                "note": linfo.get("note", ""),
                "allotted_at": linfo.get("allotted_at"),
                "updated_at": linfo.get("updated_at"),
            })

        out.sort(key=lambda x: (x["updated_at"] or x["allotted_at"] or "", x["payment_id"]), reverse=True)
        conn.commit()
        resp = jsonify(ok=True, allotments=out)
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    except Exception as e:
        app.logger.exception("list_allotments failed")
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.get("/api/hostels/summary")
def hostels_summary():
    """Return per-hostel room and bed availability grouped by Boys and Girls in fill order."""
    sheets_sync.load_persisted_retries(get_conn)
    sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False, min_interval=4.0)
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        ensure_performance_indexes(cur)
        if sheets_sync.is_configured():
            sheets_sync.wake_outbox_worker(get_conn)
        only_ready = ONLY_READY_ROOMS
        order = FILL_ORDER
        try:
            settings = get_app_settings(cur)
            only_ready = settings["only_ready_rooms"]
            order = settings["fill_order"]
        except Exception:
            pass
        eligible_cond = (
            '(r."Cleaning" = TRUE AND r."Lock Put" = TRUE '
            'AND COALESCE(r."Bed", r."Capacity") >= r."Capacity" '
            'AND COALESCE(r."edit_frozen", FALSE) = FALSE)'
            if only_ready else '(1=1)'
        )
        cap_expr = (
            'CASE WHEN r."Capacity" <= COALESCE(r."Bed", r."Capacity") AND r."Capacity" <= 5 '
            'THEN (CASE WHEN r."Capacity" < 0 THEN 0 ELSE r."Capacity" END) '
            'WHEN COALESCE(r."Bed", r."Capacity") <= 5 '
            'THEN (CASE WHEN COALESCE(r."Bed", r."Capacity") < 0 THEN 0 ELSE COALESCE(r."Bed", r."Capacity") END) '
            'ELSE 5 END'
        )
        eff_cap_expr = f'(CASE WHEN {eligible_cond} THEN ({cap_expr}) ELSE 0 END)'
        used_expr = (
            '(CASE WHEN a."Mem 1" IS NOT NULL AND a."Mem 1" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 2" IS NOT NULL AND a."Mem 2" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 3" IS NOT NULL AND a."Mem 3" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 4" IS NOT NULL AND a."Mem 4" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 5" IS NOT NULL AND a."Mem 5" <> \'\' THEN 1 ELSE 0 END)'
        )
        free_expr = (
            f'(CASE WHEN {eligible_cond} AND ({cap_expr}) > ({used_expr}) '
            f'THEN ({cap_expr}) - ({used_expr}) ELSE 0 END)'
        )
        cur.execute(
            f'SELECT htype, hname, '
            f'COUNT(*), '
            f'SUM(CASE WHEN eff_cap > 0 AND free_beds = eff_cap THEN 1 ELSE 0 END), '
            f'SUM(CASE WHEN eff_cap > 0 AND free_beds > 0 AND free_beds < eff_cap THEN 1 ELSE 0 END), '
            f'SUM(CASE WHEN eff_cap = 0 OR free_beds = 0 THEN 1 ELSE 0 END), '
            f'SUM(CASE WHEN free_beds > 0 THEN 1 ELSE 0 END), '
            f'COALESCE(SUM(eff_cap), 0), '
            f'COALESCE(SUM(free_beds), 0) '
            f'FROM (SELECT r."Hostel Type" AS htype, r."Hostel Name" AS hname, ({eff_cap_expr}) AS eff_cap, ({free_expr}) AS free_beds '
            f'FROM Rooms r LEFT JOIN Allocations a '
            f'ON a."Hostel Name" = r."Hostel Name" AND a."Room Number" = r."Room Number" '
            f'WHERE r."Hostel Type" IN (\'Boys\', \'Girls\')) sub '
            f'GROUP BY htype, hname'
        )
        grouped = {"Boys": [], "Girls": []}
        for htype, hname, total_rooms, empty_rooms, partial_rooms, full_rooms, rooms_with_free, total_beds, free_beds in cur.fetchall():
            g_order = order.get(htype, [])
            grouped[htype].append({
                "hostel": hname,
                "horder": g_order.index(hname) if hname in g_order else len(g_order),
                "total_rooms": int(total_rooms or 0),
                "empty_rooms": int(empty_rooms or 0),
                "partial_rooms": int(partial_rooms or 0),
                "full_rooms": int(full_rooms or 0),
                "rooms_with_free": int(rooms_with_free or 0),
                "total_beds": int(total_beds or 0),
                "free_beds": int(free_beds or 0),
            })
        out = {}
        for gender in ("Boys", "Girls"):
            items = sorted(grouped[gender], key=lambda x: (x["horder"], x["hostel"]))
            for idx, item in enumerate(items, start=1):
                item["fill_rank"] = idx
            out[gender] = items
        return jsonify(ok=True, hostels=out)
    except Exception as e:
        app.logger.exception("hostels_summary failed")
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.get("/api/rooms/available")
def list_available_rooms():
    """Return all rooms with capacity, free beds, and current occupants for room reassignment."""
    conn = None
    try:
        sheets_sync.pull_sheet_to_db(get_conn)
        sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False, min_interval=4.0)
        conn = get_conn()
        cur = conn.cursor()
        with_occupants = str(request.args.get("with_occupants", "1")).strip() != "0"
        out = []
        for gender in ("Boys", "Girls"):
            rooms = load_rooms(cur, gender)
            if with_occupants:
                occupant_details(cur, rooms)
            for r in rooms:
                used = sum(1 for m in r["members"] if m)
                out.append({
                    "hostel": r["hostel"],
                    "room": r["room"],
                    "type": gender,
                    "cap": r["cap"],
                    "used": used,
                    "free": r["free"],
                    "password": r["password"],
                    "cleaning": r.get("cleaning", True),
                    "lock_put": r.get("lock_put", True),
                    "occupants": r.get("occupants", []),
                })
        out.sort(key=lambda x: (x["type"] != "Boys", x["hostel"], x["room"]))
        return jsonify(ok=True, rooms=out)
    except Exception as e:
        app.logger.exception("list_available_rooms failed")
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.post("/api/allotments/<raw_pid>/rooms")
def update_allotment_rooms(raw_pid):
    """Reassign rooms for an already-allotted group via the website."""
    pid = normalize_pid(raw_pid)
    body = request.get_json(silent=True) or {}
    assignments = body.get("assignments") or []
    note = body.get("note")
    if note is not None:
        note = str(note).strip()

    if not pid:
        return jsonify(ok=False, error="Payment ID is required."), 400

    # Fail-closed Room eligibility validation (Bed/Capacity/Cleaning/Lock) before locking, capped at 1.5s.
    val_res = sheets_sync.validate_rooms_from_sheet(get_conn, max_age=0.5, total_timeout=1.5)
    if not val_res.get("ok", True):
        return jsonify(ok=False, retryable=True, error=val_res.get("error") or "Cannot verify room status with Google Sheets."), 503

    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            lock_for_allotment(cur)

            booking = find_booking(cur, pid)
            if not booking:
                conn.rollback()
                return jsonify(ok=False, error=f"Booking '{pid}' not found."), 404
            if booking["locked"]:
                conn.rollback()
                return jsonify(ok=False, error=f"Booking '{pid}' is merged into {booking['merged_into']['payment_id']}."), 400

            # Normalize and aggregate requested assignments
            req_map = {}
            for item in assignments:
                hostel = str(item.get("hostel") or "").strip()
                try:
                    room_no = int(item.get("room"))
                    beds = int(item.get("beds") or 0)
                except (TypeError, ValueError):
                    conn.rollback()
                    return jsonify(ok=False, error="Invalid room or bed count."), 400
                if not hostel or beds <= 0:
                    continue
                key = (hostel, room_no)
                req_map[key] = req_map.get(key, 0) + beds

            # Load room metadata for validation
            room_lookup = {}
            for gender in ("Boys", "Girls"):
                for r in load_rooms(cur, gender):
                    r["type"] = gender
                    room_lookup[(r["hostel"], r["room"])] = r

            req_boys = 0
            req_girls = 0
            for key, beds in req_map.items():
                rm = room_lookup.get(key)
                if not rm:
                    conn.rollback()
                    return jsonify(ok=False, error=f"Room {key[0]} {key[1]} not found."), 404
                if rm["type"] == "Boys":
                    req_boys += beds
                else:
                    req_girls += beds

            if req_boys != booking["males"] or req_girls != booking["females"]:
                conn.rollback()
                return jsonify(
                    ok=False,
                    error=f"Assigned beds must match group size: need {booking['males']} Boys and {booking['females']} Girls "
                          f"(got {req_boys} Boys, {req_girls} Girls).",
                ), 400

            # Remove existing beds for pid and all merged members from Allocations
            # so any vacated rooms become immediately available ("unlocked") for new allocations.
            touched_rooms = set()
            group_pid_list = list(group_pids_of(cur, pid))
            group_pid_set = set(group_pid_list)
            cond = " OR ".join(f'"{c}" = ANY(%s)' for c in MEM_COLS)
            cur.execute(
                'SELECT "Hostel Name", "Room Number", ' + ", ".join(f'"{c}"' for c in MEM_COLS) +
                f' FROM Allocations WHERE {cond}',
                tuple([group_pid_list] * len(MEM_COLS)),
            )
            for row in cur.fetchall():
                old_hostel, old_room = row[0], row[1]
                touched_rooms.add((old_hostel, old_room))
                new_mems = [None if m in group_pid_set else m for m in row[2:]]
                if any(new_mems):
                    cur.execute(
                        'UPDATE Allocations SET ' + ", ".join(f'"{c}" = %s' for c in MEM_COLS) +
                        ' WHERE "Hostel Name" = %s AND "Room Number" = %s',
                        (*new_mems, old_hostel, old_room),
                    )
                else:
                    cur.execute(
                        'DELETE FROM Allocations WHERE "Hostel Name" = %s AND "Room Number" = %s',
                        (old_hostel, old_room),
                    )

            # Reload fresh room availability after clearing old beds, then write new beds per member ID
            fresh_lookup = {}
            for gender in ("Boys", "Girls"):
                for r in load_rooms(cur, gender):
                    r["type"] = gender
                    fresh_lookup[(r["hostel"], r["room"])] = r

            boys_plan, girls_plan = [], []
            for key, beds in req_map.items():
                rm = fresh_lookup[key]
                if rm["free"] < beds:
                    conn.rollback()
                    return jsonify(
                        ok=False,
                        error=f"Room {key[0]} {key[1]} only has {rm['free']} free beds (requested {beds}).",
                    ), 400
                if rm["type"] == "Boys":
                    boys_plan.append((rm, beds))
                else:
                    girls_plan.append((rm, beds))
                touched_rooms.add(key)

            if boys_plan:
                write_group_plan(cur, boys_plan, booking, "Boys")
            if girls_plan:
                write_group_plan(cur, girls_plan, booking, "Girls")

            given = rooms_of(cur, pid)
            upsert_allotment_log(cur, booking, given, note=note)
            bump_allotments_version(cur)
            if sheets_sync.is_configured():
                sheets_sync.enqueue_outbox_batch(cur, [("allocations", None), ("allotted_rooms", None)])
            conn.commit()

            sheets_sync.wake_outbox_worker(get_conn)

            occupant_details(cur, given)
            return jsonify(
                ok=True,
                booking=booking,
                rooms=given,
                members=member_list(given, pid, booking["males"], booking["females"]),
            )
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return run_endpoint_tx(_tx, f"update_allotment_rooms({pid})")


@app.get("/api/settings/fill-order")
def get_fill_order_api():
    conn = None
    try:
        sheets_sync.pull_sheet_to_db(get_conn)
        sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False, min_interval=4.0)
        conn = get_conn()
        cur = conn.cursor()
        settings = get_app_settings(cur)
        conn.commit()
        cur.execute('SELECT DISTINCT "Hostel Type", "Hostel Name" FROM Rooms ORDER BY "Hostel Type", "Hostel Name"')
        known_hostels = {"Boys": [], "Girls": []}
        for htype, hname in cur.fetchall():
            if htype in known_hostels and hname:
                known_hostels[htype].append(hname)
        return jsonify(
            ok=True,
            fill_order=settings["fill_order"],
            only_ready_rooms=settings["only_ready_rooms"],
            known_hostels=known_hostels,
        )
    except Exception as e:
        app.logger.exception("get_fill_order_api failed")
        return jsonify(ok=False, error=f"Server error: {e}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.post("/api/settings/fill-order")
def save_fill_order_api():
    body = request.get_json(silent=True) or {}
    raw_order = body.get("fill_order") or {}
    boys = [str(h).strip() for h in (raw_order.get("Boys") or []) if str(h).strip()]
    girls = [str(h).strip() for h in (raw_order.get("Girls") or []) if str(h).strip()]
    only_ready = bool(body.get("only_ready_rooms", False))
    new_order = {"Boys": list(dict.fromkeys(boys)), "Girls": list(dict.fromkeys(girls))}

    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            lock_for_allotment(cur)
            ensure_settings_table(cur)
            cur.execute(
                """
                INSERT INTO public.app_settings (key, value, updated_at)
                VALUES ('fill_order', %s, NOW()), ('only_ready_rooms', %s, NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                """,
                (json.dumps(new_order), "true" if only_ready else "false"),
            )
            conn.commit()
            return jsonify(ok=True, fill_order=new_order, only_ready_rooms=only_ready)
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return run_endpoint_tx(_tx, "save_fill_order")


@app.get("/api/sheet-info")
def sheet_info():
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    return jsonify(ok=bool(sheet_id), sheet_id=sheet_id)


@app.get("/api/sync/status")
def sync_status():
    return jsonify(ok=True, **sheets_sync.get_retry_status(get_conn))


@app.route("/api/sync", methods=["GET", "POST"])
def manual_sync():
    """Force an immediate Sheet -> DB pull (can be triggered by Google Apps Script onEdit)."""
    result = sheets_sync.pull_sheet_to_db(get_conn, force=True)
    status_code = 200 if result.get("synced") or result.get("reason") else 500
    return jsonify(ok=bool(result.get("synced")), **result), status_code


@app.post("/api/reset")
def reset_allotments():
    """Clear all Allocations, allotment_logs, and Merged Into in DB and sync empty state to Sheets."""
    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            lock_for_allotment(cur)
            ensure_allotment_logs_table(cur)
            cur.execute("DELETE FROM Allocations")
            cur.execute("DELETE FROM public.allotment_logs")
            cur.execute(
                'UPDATE Registrations SET "Merged Into" = NULL '
                'WHERE "Merged Into" IS NOT NULL RETURNING "Payment ID"'
            )
            cleared_merged_pids = [r[0] for r in cur.fetchall()]
            bump_allotments_version(cur)
            if sheets_sync.is_configured():
                if cleared_merged_pids:
                    sheets_sync.enqueue_outbox(cur, "registrations", cleared_merged_pids)
                sheets_sync.enqueue_outbox(cur, "allocations")
                sheets_sync.enqueue_outbox(cur, "allotted_rooms")
            conn.commit()
            if sheets_sync.is_configured():
                sheets_sync.wake_outbox_worker(get_conn)
            return jsonify(ok=True, message="All allotments and group merges cleared to 0.")
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return run_endpoint_tx(_tx, "reset_allotments")


@app.route("/api/sync/push", methods=["POST"])
def manual_push():
    """Force a full DB -> Google Sheet overwrite (useful for initial Sheet population)."""
    conn = None
    try:
        conn = get_conn()
        counts = sheets_sync.sync_all_to_sheet(conn)
        return jsonify(ok=True, **counts)
    except Exception as e:
        app.logger.exception("manual_push failed")
        return jsonify(ok=False, error=str(e)), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.post("/api/rooms/freeze")
def freeze_rooms_api():
    """Freeze a room or entire hostel (edit_frozen = TRUE) before manual Google Sheets edits."""
    body = request.get_json(silent=True) or {}
    hostel = str(body.get("hostel") or "").strip()
    room_no = body.get("room")
    if not hostel:
        return jsonify(ok=False, error="Hostel name is required."), 400

    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            lock_for_allotment(cur)
            ensure_phase3_schema(cur)
            if room_no is not None and str(room_no).strip() != "":
                cur.execute(
                    'UPDATE Rooms SET "edit_frozen" = TRUE, "config_version" = COALESCE("config_version", 1) + 1 '
                    'WHERE "Hostel Name" = %s AND "Room Number" = %s',
                    (hostel, int(room_no)),
                )
            else:
                cur.execute(
                    'UPDATE Rooms SET "edit_frozen" = TRUE, "config_version" = COALESCE("config_version", 1) + 1 '
                    'WHERE "Hostel Name" = %s',
                    (hostel,),
                )
            affected = cur.rowcount
            sheets_sync._bump_sync_state(cur, "rooms_config")
            bump_allotments_version(cur)
            conn.commit()
            return jsonify(ok=True, frozen=affected, hostel=hostel, room=room_no)
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return run_endpoint_tx(_tx, "freeze_rooms")


@app.post("/api/rooms/unfreeze")
def unfreeze_rooms_api():
    """Verify updated Google Sheets room config first, then unfreeze (edit_frozen = FALSE)."""
    body = request.get_json(silent=True) or {}
    hostel = str(body.get("hostel") or "").strip()
    room_no = body.get("room")
    if not hostel:
        return jsonify(ok=False, error="Hostel name is required."), 400

    # Never auto-unfreeze without verifying latest Google Sheets configuration when configured.
    if sheets_sync.is_configured():
        val_res = sheets_sync.validate_rooms_from_sheet(get_conn, max_age=0.0, total_timeout=2.0)
        if not val_res.get("ok", False):
            return jsonify(
                ok=False,
                retryable=True,
                error=val_res.get("error") or "Cannot verify updated Sheet configuration before unfreezing.",
            ), 503

    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            lock_for_allotment(cur)
            ensure_phase3_schema(cur)
            if room_no is not None and str(room_no).strip() != "":
                cur.execute(
                    'UPDATE Rooms SET "edit_frozen" = FALSE, "config_version" = COALESCE("config_version", 1) + 1 '
                    'WHERE "Hostel Name" = %s AND "Room Number" = %s',
                    (hostel, int(room_no)),
                )
            else:
                cur.execute(
                    'UPDATE Rooms SET "edit_frozen" = FALSE, "config_version" = COALESCE("config_version", 1) + 1 '
                    'WHERE "Hostel Name" = %s',
                    (hostel,),
                )
            affected = cur.rowcount
            sheets_sync._bump_sync_state(cur, "rooms_config")
            bump_allotments_version(cur)
            conn.commit()
            return jsonify(ok=True, unfrozen=affected, hostel=hostel, room=room_no)
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return run_endpoint_tx(_tx, "unfreeze_rooms")


@app.post("/api/webhooks/sheets-edit")
def webhook_sheets_edit():
    """Authenticated Google Apps Script onEdit webhook with replay protection."""
    timer = _RequestTimer("webhook_sheets_edit")
    secret = os.environ.get("SHEETS_WEBHOOK_SECRET", "").strip()
    if not secret:
        return jsonify(ok=False, error="Webhook secret is not configured."), 503

    ts_raw = (request.headers.get("X-Webhook-Timestamp") or "").strip()
    nonce = (request.headers.get("X-Webhook-Nonce") or "").strip()
    sig = (request.headers.get("X-Webhook-Signature") or "").strip().lower()
    raw_body = request.get_data(as_text=True) or ""

    try:
        ts_val = int(ts_raw)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Invalid webhook timestamp."), 401
    now_sec = int(time.time())
    if abs(now_sec - ts_val) > 60 or not nonce or not sig:
        return jsonify(ok=False, error="Expired or incomplete webhook headers."), 401

    expected = hmac.new(
        secret.encode("utf-8"),
        f"{ts_raw}.{nonce}.{raw_body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()
    if not hmac.compare_digest(expected, sig):
        return jsonify(ok=False, error="Invalid webhook signature."), 401

    body = request.get_json(silent=True) or {}
    timer.mark("auth_parse")

    is_discover = str(body.get("action") or "").strip().lower() == "discover_tabs"

    def _run_webhook_tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            timer.mark("db_conn")
            lock_for_allotment(cur)
            timer.mark("lock_wait")
            ensure_phase3_schema(cur)
            ensure_sync_state_table(cur)

            # Persistent replay protection in 1 round trip
            from datetime import datetime, timedelta, timezone
            exp_str = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute(
                "INSERT INTO public.webhook_nonces (nonce, expires_at) VALUES (%s, %s) "
                "ON CONFLICT (nonce) DO NOTHING RETURNING 1",
                (nonce, exp_str),
            )
            if cur.fetchone() is None:
                conn.rollback()
                timer.mark("nonce_check")
                timer.log(401)
                return jsonify(ok=False, error="Replayed webhook nonce."), 401
            timer.mark("nonce_write")

            if is_discover:
                conn.commit()
                return None

            res = sheets_sync.apply_webhook_rows(
                cur,
                body.get("tab"),
                body.get("headers") or [],
                body.get("rows") or [],
                edited_at_ms=body.get("edited_at_ms"),
            )
            timer.mark("apply_rows")
            conn.commit()
            timer.mark("commit")
            timer.log(200)
            return jsonify(ok=True, **res)
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    resp = run_endpoint_tx(_run_webhook_tx, "webhook_sheets_edit")
    if is_discover and resp is None:
        d_res = sheets_sync.discover_new_hostels_from_sheet(get_conn, force=True)
        timer.mark("discover_tabs")
        timer.log(200 if d_res.get("ok") else 500)
        return jsonify(kind="discover_tabs", **d_res), (200 if d_res.get("ok") else 500)
    return resp


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    ssl = "adhoc" if os.environ.get("LOCAL_HTTPS") == "1" else None
    app.run(host="0.0.0.0", port=port, ssl_context=ssl, threaded=True)
