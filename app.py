"""
Techfest hospi desk - scan a QR (Payment ID) and allot hostel rooms.

Run locally:   DATABASE_URL=postgresql://... python app.py
Run on Render: gunicorn app:app
"""

import hashlib
from room_ids import room_id, room_sort_key, room_pair_key, room_payload
import hmac
import csv
import io
import json
import os
import random
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import psycopg
try:
    from psycopg_pool import ConnectionPool
except ImportError:
    ConnectionPool = None
from flask import Flask, Response, g, jsonify, make_response, redirect, render_template, request, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash

from allocator import plan_gender, plan_gender_partial
import allocation_recovery
import allocation_emails
import waiting_list
import allocation_whatsapp
import bulk_allot
from registrations_csv import CsvImportError, HEADERS as REG_CSV_HEADERS, MAX_CSV_BYTES, parse_registration_csv, upsert_registrations
import sheets_sync
import disaster_recovery as dr
import recovery_worker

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
    "/live/",
)
VALID_COUNTERS = (1, 2, 3)
LIVE_DISPLAY_MAX_AGE_SEC = int(os.environ.get("LIVE_DISPLAY_MAX_AGE_SEC", "900"))
OPERATOR_TOKEN_MAX_AGE = 7 * 24 * 60 * 60
_rl_lock = threading.Lock()
_rl_buckets = {}  # (bucket, ip) -> [timestamps]
_revoked_tokens = set()
_revoked_display_tokens = set()
DISPLAY_TOKEN_MAX_AGE = OPERATOR_TOKEN_MAX_AGE


def _normalized_origin(value):
    """Accept an HTTP(S) origin, never a URL with a path or credentials."""
    try:
        if not value or any(c.isspace() for c in value):
            return None
        parsed = urlsplit(value)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment):
            return None
        port = parsed.port
        host = parsed.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        if port is not None and port != {"http": 80, "https": 443}[parsed.scheme]:
            host += f":{port}"
        return f"{parsed.scheme}://{host}"
    except ValueError:
        return None


def _trusted_browser_origin(origin):
    normalized = _normalized_origin(origin)
    if normalized is None:
        return False
    # The installed Android WebView uses this fixed secure origin. Keep it
    # explicit rather than reopening API CORS to arbitrary websites.
    if normalized in {"https://localhost", "http://localhost"}:
        return True
    if normalized == _normalized_origin(request.host_url.rstrip("/")):
        return True
    configured = {
        _normalized_origin(value.strip().rstrip("/"))
        for value in os.environ.get("FRONTEND_ORIGINS", "").split(",")
    }
    return normalized in configured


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


def _check_secret_or_hash(password, plain_env, hash_env):
    """Verify password against a PBKDF2/scrypt hash env var or plain env var."""
    pwd = str(password or "")
    if not pwd:
        return False
    h_val = os.environ.get(hash_env, "").strip()
    if h_val:
        try:
            return bool(check_password_hash(h_val, pwd))
        except Exception:
            return False
    p_val = os.environ.get(plain_env, "").strip()
    if p_val:
        return secrets.compare_digest(pwd, p_val)
    return False


def _normalize_account_name(raw_account):
    """Normalize account selector to 'admin' or counter int 1..3, or None if invalid."""
    text = str(raw_account or "").strip().lower()
    if not text or text == "admin":
        return "admin"
    for n in VALID_COUNTERS:
        if text in (str(n), f"operator{n}", f"operator_{n}", f"operator {n}", f"counter{n}", f"counter_{n}", f"counter {n}"):
            return n
    return None


def _verify_account_credentials(raw_account, password):
    """Verify admin or operator 1/2/3 credentials from server env vars."""
    acct = _normalize_account_name(raw_account)
    if acct is None:
        return None
    if acct == "admin":
        admin_hash = os.environ.get("ADMIN_PASSWORD_HASH", "").strip()
        if admin_hash:
            if not _check_secret_or_hash(password, "", "ADMIN_PASSWORD_HASH"):
                return None
        elif not secrets.compare_digest(str(password or ""), DESK_PASSWORD):
            return None
        return {"role": "admin", "counter_id": None, "username": "admin"}

    if _check_secret_or_hash(password, f"OPERATOR_{acct}_PASSWORD", f"OPERATOR_{acct}_PASSWORD_HASH"):
        return {"role": "operator", "counter_id": acct, "username": f"operator{acct}"}
    return None


def _verify_live_display_password(counter_id, password):
    """Verify read-only live display password for counter_id (1..3)."""
    if counter_id not in VALID_COUNTERS:
        return False
    if _check_secret_or_hash(password, f"LIVE_DISPLAY_{counter_id}_PASSWORD", f"LIVE_DISPLAY_{counter_id}_PASSWORD_HASH"):
        return True
    if _check_secret_or_hash(password, f"OPERATOR_{counter_id}_PASSWORD", f"OPERATOR_{counter_id}_PASSWORD_HASH"):
        return True
    return False


def _token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="hospi-operator-v1")


def issue_operator_token(role="admin", counter_id=None, username="admin"):
    return _token_serializer().dumps({
        "role": role,
        "counter_id": counter_id,
        "username": username,
        "jti": secrets.token_hex(8),
    })


def verify_operator_token(token):
    if not token:
        return None
    try:
        data = _token_serializer().loads(token, max_age=OPERATOR_TOKEN_MAX_AGE)
        if not isinstance(data, dict):
            return None
        role = data.get("role")
        if role not in ("operator", "admin"):
            return None
        jti = data.get("jti")
        with _rl_lock:
            if jti and jti in _revoked_tokens:
                return None
        cid = data.get("counter_id")
        return {
            "role": role,
            "counter_id": int(cid) if cid in VALID_COUNTERS else None,
            "username": str(data.get("username") or role),
        }
    except (BadSignature, SignatureExpired):
        return None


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


def _display_token_serializer():
    # Separate salt and verifier: display tokens can never be operator tokens.
    return URLSafeTimedSerializer(app.secret_key, salt="hospi-live-display-v1")


def issue_display_token(counter_id):
    return _display_token_serializer().dumps({
        "role": "display", "counter_id": counter_id,
        "username": f"display{counter_id}", "jti": secrets.token_hex(8),
    })


def verify_display_token(token):
    try:
        data = _display_token_serializer().loads(token, max_age=DISPLAY_TOKEN_MAX_AGE)
        if not isinstance(data, dict) or data.get("role") != "display":
            return None
        cid, jti = data.get("counter_id"), data.get("jti")
        if type(cid) is not int or cid not in VALID_COUNTERS or not isinstance(jti, str) or not jti:
            return None
        with _rl_lock:
            if jti in _revoked_display_tokens:
                return None
        return {"role": "display", "counter_id": cid, "username": f"display{cid}"}
    except (BadSignature, SignatureExpired):
        return None


def get_display_identity():
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return verify_display_token(auth[7:].strip())
    cid = session.get("live_display_counter")
    if type(cid) is int and cid in VALID_COUNTERS:
        return {"role": "display", "counter_id": cid, "username": f"display{cid}"}
    return None


def revoke_display_token(token):
    try:
        data = _display_token_serializer().loads(token, max_age=DISPLAY_TOKEN_MAX_AGE)
        if isinstance(data, dict) and isinstance(data.get("jti"), str):
            with _rl_lock:
                _revoked_display_tokens.add(data["jti"])
    except (BadSignature, SignatureExpired):
        pass


def get_auth_identity():
    """Return server-verified {'role', 'counter_id', 'username'} or None."""
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return verify_operator_token(auth[7:].strip())
    if session.get("desk_auth"):
        cid = session.get("counter_id")
        role = session.get("role") or ("operator" if cid in VALID_COUNTERS else "admin")
        return {
            "role": role,
            "counter_id": int(cid) if cid in VALID_COUNTERS else None,
            "username": str(session.get("username") or role),
        }
    return None


def is_operator_authorized():
    return get_auth_identity() is not None


def _live_display_auth_status(counter_id):
    """Return (allowed, http_status_if_denied) for /live/<counter_id> and /api/live/<counter_id>/state."""
    if counter_id not in VALID_COUNTERS:
        return False, 404
    # An explicit Bearer credential takes precedence over any browser cookie.
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        display = verify_display_token(auth[7:].strip())
        if display is not None:
            return display["counter_id"] == counter_id, 403
        ident = get_auth_identity()
        if ident is None:
            return False, 401
        return ident["role"] == "admin" or ident["counter_id"] == counter_id, 403
    # Dedicated read-only live display session (counter-specific)
    disp_cid = session.get("live_display_counter")
    if disp_cid is not None:
        return (int(disp_cid) == counter_id, 403)
    # Authenticated operator or admin session/token
    ident = get_auth_identity()
    if ident is not None:
        if ident["role"] == "admin":
            return True, 200
        if ident["counter_id"] == counter_id:
            return True, 200
        return False, 403
    return False, 401


@app.before_request
def protect_desk_routes():
    """Require desk session or operator Bearer token for /desk and all desk/app APIs."""
    if request.method == "OPTIONS":
        return None
    path = request.path
    if path == "/api/app/allot" and request.method == "POST":
        g.request_t0 = time.perf_counter()
    if (path == "/" or path.startswith(PUBLIC_PREFIXES)
            or re.match(r"^/api/live/[123]/state$", path)
            or re.match(r"^/api/live/\d+/(login|me|logout)$", path)):
        return None
    auth_started = time.perf_counter()
    ident = get_auth_identity()
    if path == "/api/app/allot":
        g.authentication_ms = round((time.perf_counter() - auth_started) * 1000, 2)
    if ident is None:
        if path.startswith("/api/"):
            return jsonify(ok=False, error="Unauthorized. Please sign in."), 401
        return redirect(url_for("desk_login"))
    g.auth_identity = ident
    return None

PAY_ID_RE = re.compile(r"pay_[A-Za-z0-9_.-]+", re.IGNORECASE)


def normalize_pid(raw):
    """The QR may hold the bare Payment ID, or a URL / JSON pass that contains it."""
    text = str(raw or "").strip()
    match = PAY_ID_RE.search(text)
    return match.group(0) if match else text


def normalize_email(raw):
    """Read the registered email from an existing email QR payload."""
    from urllib.parse import unquote
    text = unquote(str(raw or "").strip())
    match = re.search(r"[A-Za-z0-9.!#$%&'*+^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    return match.group(0).lower() if match else text.lower()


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
    except dr.Paused as exc:
        return jsonify(ok=False, retryable=True, error=str(exc)), 503
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "55000" or isinstance(exc, getattr(psycopg, "OperationalError", ConnectionError)):
            return jsonify(ok=False, retryable=True, error="Outcome unconfirmed. Look up the leader before retrying."), 503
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
        self.req_id = (request.headers.get("X-Request-ID") or "").strip() or secrets.token_hex(16)
        g.dr_request_id = self.req_id
        self.t0 = getattr(g, "request_t0", time.perf_counter())
        self.last = self.t0
        self.stages = {}
        self.stage_totals = {}

    def mark_stage(self, name, started):
        self.stage_totals[name] = round((time.perf_counter() - started) * 1000, 2)

    def diagnostics(self):
        now = time.perf_counter()
        stages = dict(self.stage_totals)
        recovery = getattr(g, "recovery_stages", {})
        stages.update({f"recovery_{k}_ms": v for k, v in recovery.items()})
        stages["authentication_ms"] = round(getattr(g, "authentication_ms", 0.0), 2)
        stages["recovery_coordination_ms"] = round(getattr(g, "recovery_coord_ms", 0.0), 2)
        stages["total_application_ms"] = round((now - self.t0) * 1000, 2)
        return {"total_ms": stages["total_application_ms"], "timing_scope": "Flask application from before_request through recovery finalization; excludes after_request, WSGI transmission, and client/network wait.", "overlapping": [
            "authentication_ms", "recovery_coordination_ms", "recovery_connection_ms",
            "recovery_schema_check_ms", "recovery_request_lock_ms", "recovery_registration_ms",
            "recovery_finalization_ms", "sheet_validation_ms", "database_connection_ms",
            "lock_waiting_ms", "booking_lookup_ms", "allocation_algorithm_ms",
            "database_writes_ms", "notification_outbox_enqueue_ms", "sheet_outbox_enqueue_ms",
            "live_display_publication_ms", "commit_ms", "response_preparation_ms",
            "total_application_ms",
        ], "stages_ms": stages}

    def finish_response_diagnostics(self, response):
        """Serialize diagnostics after response preparation and before recovery finalization."""
        self.mark_stage("response_preparation_ms", self.response_started)
        payload = response.get_json(silent=True)
        if isinstance(payload, dict):
            payload["timing_ms"] = self.total_ms()
            payload["timing_diagnostics"] = self.diagnostics()
            response.set_data(json.dumps(payload, default=str))
            response.headers["Content-Length"] = str(len(response.get_data()))
        return response

    def mark(self, name):
        now = time.perf_counter()
        self.stages[name] = round((now - self.last) * 1000, 2)
        self.last = now

    def total_ms(self):
        return round((time.perf_counter() - self.t0) * 1000, 2)

    def log(self, status):
        total = self.total_ms()
        recovery_ms = getattr(g, "recovery_coord_ms", None)
        app.logger.info(
            "TIMING req=%s route=%s status=%s total_ms=%.2f recovery_ms=%s stages=%s",
            self.req_id, self.route, status, total,
            "%.2f" % recovery_ms if recovery_ms is not None else "n/a",
            json.dumps(self.stages),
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
    if (not bulk_allot.in_item_context() and
            os.environ.get("BULK_ALLOT_ENABLED", "false").strip().lower() in ("1", "true", "yes")):
        cur.execute("SELECT 1 FROM public.bulk_allot_jobs WHERE status IN ('queued','running','paused') LIMIT 1")
        if cur.fetchone():
            raise dr.Paused("Bulk allocation is active; individual allocation is temporarily paused.")
    if dr.enabled():
        dr.authorize(cur, getattr(g, "dr_generation", None), inbound=request.endpoint == "webhook_sheets_edit")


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


def upsert_allotment_log(cur, booking, rooms, note=None, action="update"):
    """Insert or update the allotment log entry for a leader Payment ID."""
    ensure_allotment_logs_table(cur)
    group_name = booking.get("team") or booking.get("name") or booking["payment_id"]
    rooms_summary = ", ".join(
        f"{r['hostel']} - {r['room']} ({r['mine']} {'bed' if r['mine'] == 1 else 'beds'})"
        for r in (rooms or [])
    )
    merged_json = json.dumps(booking.get("merged_members") or [])
    if rooms:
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
        RETURNING id
        """,
        (booking["payment_id"], action, rooms_summary, note),
    )
    return cur.fetchone()[0]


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
        "phone": row[7] if len(row) > 7 else None,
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
        'SELECT "Payment ID", "Name", "Team Name", "Email", "Total Males", "Total Females", "Merged Into", "Phone" '
        'FROM Registrations WHERE "Payment ID" = %s', (pid,))
    row = cur.fetchone()
    return _build_booking(cur, row) if row else None


def find_booking_by_email(cur, email):
    cur.execute(
        'SELECT "Payment ID", "Name", "Team Name", "Email", "Total Males", "Total Females", "Merged Into", "Phone" '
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
    cur.execute('SELECT "Email" FROM Registrations WHERE "Payment ID" = ANY(%s)', (pids,))
    emails = [r[0] for r in cur.fetchall() if r[0]]
    cond = " OR ".join(f'a."{c}" = ANY(%s)' for c in MEM_COLS)
    cur.execute(
        'SELECT a."Hostel Name", a."Room Number", r."Hostel Type", r."Capacity", r."Password", '
        + ", ".join(f'a."{c}"' for c in MEM_COLS) +
        ' FROM Allocations a JOIN Rooms r '
        'ON r."Hostel Name" = a."Hostel Name" AND r."Room Number" = a."Room Number" '
        f'WHERE {cond} ORDER BY a."Hostel Name", a."Room Number"',
        tuple([emails] * len(MEM_COLS)))
    pid_set = set(emails)
    out = []
    for row in cur.fetchall():
        members = [m for m in row[5:] if m]
        out.append({"hostel": row[0], "room": room_id(row[1]), "type": row[2], "cap": row[3],
                    "password": row[4], "members": members,
                    "mine": sum(1 for m in members if m in pid_set)})
    out.sort(key=lambda r: (r["hostel"], room_sort_key(r["room"])))
    return out


def write_group_plan(cur, plan, booking, gender):
    """Distribute planned beds across the leader and each merged group using remaining unallotted counts."""
    key = "males" if gender == "Boys" else "females"
    own_key = "own_males" if gender == "Boys" else "own_females"
    raw_shares = []
    if booking.get(own_key, 0) > 0:
        raw_shares.append([booking["payment_id"], booking[own_key]])
    for m in booking.get("merged_members") or []:
        if m.get(key, 0) > 0:
            raw_shares.append([m["payment_id"], m[key]])

    # Subtract already-allotted beds of this gender so incremental waiting-list clearances
    # preserve exact registration ownership across leader and merged members.
    share_pids = [spid for spid, _ in raw_shares]
    used_by_pid = {}
    if share_pids:
        cur.execute(
            'SELECT "Payment ID", "Email" FROM Registrations WHERE "Payment ID" = ANY(%s)',
            (share_pids,),
        )
        email_to_pids = {}
        emails = []
        for spid, em in cur.fetchall():
            if em:
                em_s = str(em).strip()
                email_to_pids.setdefault(em_s, []).append(spid)
                emails.append(em_s)
        if emails:
            cond = " OR ".join(f'a."{c}" = ANY(%s)' for c in MEM_COLS)
            cur.execute(
                'SELECT ' + ", ".join(f'a."{c}"' for c in MEM_COLS) +
                ' FROM Allocations a JOIN Rooms r '
                'ON r."Hostel Name" = a."Hostel Name" AND r."Room Number" = a."Room Number" '
                f'WHERE r."Hostel Type" = %s AND ({cond})',
                (gender, *[emails] * len(MEM_COLS)),
            )
            email_counts = {}
            for row in cur.fetchall():
                for m in row:
                    if m and str(m).strip() in email_to_pids:
                        ms = str(m).strip()
                        email_counts[ms] = email_counts.get(ms, 0) + 1
            for em_s, cnt in email_counts.items():
                rem_cnt = cnt
                for spid in email_to_pids.get(em_s, []):
                    if rem_cnt <= 0:
                        break
                    cap_s = next((c for p, c in raw_shares if p == spid), 0)
                    take_u = min(rem_cnt, cap_s)
                    used_by_pid[spid] = used_by_pid.get(spid, 0) + take_u
                    rem_cnt -= take_u

    shares = []
    for spid, total_s in raw_shares:
        rem_s = max(0, total_s - used_by_pid.get(spid, 0))
        if rem_s > 0:
            shares.append([spid, rem_s])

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
            raise ValueError("Planned beds exceed remaining unallotted registration shares.")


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
    sql += (
            ' AND r."Cleaning" = TRUE AND r."Lock Put" = TRUE '
            'AND COALESCE(r."Bed", 0) > 0'
        )
    cur.execute(sql, (gender,))
    rooms = []
    for row in cur.fetchall():
        members = list(row[4:9])
        used = sum(1 for m in members if m)
        raw_cap = int(row[2])
        bed_val = int(row[12]) if row[12] is not None else 0
        cap = max(0, min(raw_cap, bed_val, len(MEM_COLS)))
        priority = 1 if bed_val >= raw_cap else 2
        rooms.append({
            "hostel": row[0], "room": room_id(row[1]), "cap": cap, "password": row[3],
            "members": members, "free": max(cap - used, 0), "has_row": bool(row[9]),
            "cleaning": bool(row[10]), "lock_put": bool(row[11]),
            "priority": priority,
            "horder": order.index(row[0]) if row[0] in order else len(order),
        })
    rooms.sort(key=lambda r: (r["horder"], r["hostel"], room_sort_key(r["room"])))
    return rooms


def write_room(cur, room, pid, count):
    """Put `count` beds for pid into the first empty Mem slots of the room."""
    cur.execute('SELECT "Email" FROM Registrations WHERE "Payment ID" = %s', (pid,))
    registered = cur.fetchone()
    if not registered or not registered[0]:
        raise ValueError("A registered email is required for allotment.")
    email = registered[0]
    orig_count = count
    members = list(room["members"])
    for i in range(len(members)):
        if count and not members[i]:
            members[i] = email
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
            'SELECT "Email", "Name", "Team Name" FROM Registrations WHERE "Email" = ANY(%s)',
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
    for r in sorted(room_list, key=lambda x: (x["type"] != "Boys", x["hostel"], room_sort_key(x["room"]))):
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
    return render_template("index.html", is_admin=get_auth_identity()["role"] == "admin", dr_enabled=dr.enabled(), recovery_owner=allocation_recovery.owner(get_auth_identity()))


def _build_live_display_payload(booking, given, waiting=None):
    """Build sanitized display payload (no email, phone, payment_id, or unrelated occupants)."""
    boys_rooms = []
    girls_rooms = []
    boys_allotted = 0
    girls_allotted = 0
    for r in given or []:
        persons = int(r.get("mine", 0) or 0)
        if persons <= 0:
            continue
        item = {
            "hostel": str(r.get("hostel") or ""),
            "room": r.get("room"),
            "password": str(r.get("password") or ""),
            "persons": persons,
        }
        if r.get("type") == "Boys":
            boys_rooms.append(item)
            boys_allotted += persons
        elif r.get("type") == "Girls":
            girls_rooms.append(item)
            girls_allotted += persons
    total_boys = int(booking.get("males", 0))
    total_girls = int(booking.get("females", 0))
    boys_waiting = int((waiting or {}).get("remaining_males") or 0)
    girls_waiting = int((waiting or {}).get("remaining_females") or 0)
    if waiting is not None:
        allotment_status = str(waiting.get("status") or "FULLY_ALLOTTED")
        if waiting.get("allotted_males") is not None:
            boys_allotted = int(waiting.get("allotted_males") or 0)
        if waiting.get("allotted_females") is not None:
            girls_allotted = int(waiting.get("allotted_females") or 0)
    else:
        allotment_status = "FULLY_ALLOTTED"
    return {
        "team_name": str(booking.get("team") or booking.get("name") or "Guest Group"),
        "leader_name": str(booking.get("name") or ""),
        "total_participants": total_boys + total_girls,
        "total_boys": total_boys,
        "total_girls": total_girls,
        "allotted_participants": boys_allotted + girls_allotted,
        "boys_allotted": boys_allotted,
        "girls_allotted": girls_allotted,
        "boys_waiting": boys_waiting,
        "girls_waiting": girls_waiting,
        "allotment_status": allotment_status,
        "boys_rooms": boys_rooms,
        "girls_rooms": girls_rooms,
    }


def _publish_counter_display(cur, counter_id, payment_id, booking, given, waiting=None):
    """Atomically publish committed allotment details to counter_displays inside caller's tx."""
    if counter_id not in VALID_COUNTERS:
        return None
    op = getattr(g, "allocation_operation", None)
    cur.execute("INSERT INTO public.allocation_counter_intents(counter_id,request_id) VALUES (%s,NULL) "
                "ON CONFLICT DO NOTHING", (counter_id,))
    cur.execute("SELECT request_id FROM public.allocation_counter_intents WHERE counter_id=%s FOR UPDATE", (counter_id,))
    latest = cur.fetchone()[0]
    if op and latest != op["id"]:
        return None  # A parked/retried/older request must not replace newer display data.
    if not op:
        cur.execute("UPDATE public.allocation_counter_intents SET request_id=NULL, revision=revision+1, published_version=NULL WHERE counter_id=%s", (counter_id,))
    payload = _build_live_display_payload(booking, given, waiting=waiting)
    cur.execute(
        "INSERT INTO public.counter_displays "
        "(counter_id, state, payment_id, payload_json, version, updated_at) "
        "VALUES (%s, 'ALLOTTED', %s, %s, 2, NOW()) "
        "ON CONFLICT (counter_id) DO UPDATE SET "
        "state = EXCLUDED.state, payment_id = EXCLUDED.payment_id, "
        "payload_json = EXCLUDED.payload_json, "
        "version = COALESCE(counter_displays.version, 1) + 1, updated_at = NOW() "
        "RETURNING version",
        (int(counter_id), payment_id, json.dumps(payload)),
    )
    row = cur.fetchone()
    version = int(row[0]) if row else None
    cur.execute("UPDATE public.allocation_counter_intents SET revision=revision+1, published_version=%s WHERE counter_id=%s",
                (version, counter_id))
    return version


def _operator_display_identity():
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    return ident if ident and ident.get("role") == "operator" and ident.get("counter_id") in VALID_COUNTERS else None


def _intentional_lookup():
    body = request.get_json(silent=True) or {}
    token = body.get("display_intent")
    op = getattr(g, "allocation_operation", None)
    return bool(_operator_display_identity() and op and token == op["id"])


def _existing_display_details(cur, booking):
    # Exactly the same room and gender helpers as fresh allotments. Resolve a
    # scanned merged member to its authoritative group leader before display.
    pid = booking["merged_into"]["payment_id"] if booking["locked"] else booking["payment_id"]
    leader = find_booking(cur, pid) if pid != booking["payment_id"] else booking
    given = rooms_of(cur, pid) if leader else []
    wait_entry = waiting_list.get_waiting_entry(cur, pid) if leader else None
    has_pending_wait = bool(wait_entry and (wait_entry["remaining_males"] > 0 or wait_entry["remaining_females"] > 0))
    if not given and not has_pending_wait:
        return None
    if given:
        occupant_details(cur, given)
    counter = _operator_display_identity()["counter_id"]
    version = _publish_counter_display(cur, counter, pid, leader, given, waiting=wait_entry)
    allotment_status = wait_entry["status"] if has_pending_wait else "FULLY_ALLOTTED"
    result = dict(
        ok=True, already=True, allotted=bool(given), allotment_status=allotment_status,
        waiting=wait_entry, waiting_summary=waiting_list.active_waiting_summary(cur),
        booking=leader, rooms=given,
        members=member_list(given, pid, leader["males"], leader["females"]) if given else [],
        live_counter_id=counter, live_version=version,
    )
    if request.endpoint == "app_lookup":
        result["lookup_payment_id"] = booking["payment_id"]
    allocation_recovery.commit_result(cur, result, pid)
    return result


def _scan_existing_display(pid):
    if not _intentional_lookup():
        return None
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='500ms'")
            # Short database-only snapshot, serialized with transfers/resets.
            # Do not authorize or change disaster-recovery allocation authority.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
            allocation_recovery.fence(cur)
            booking = find_booking(cur, pid)
            result = _existing_display_details(cur, booking) if booking else None
            if not result:
                conn.rollback()
                return None
            conn.commit()
            return _no_store_response(jsonify(result))
    except psycopg.errors.LockNotAvailable:
        return jsonify(ok=False, retryable=True, error="Allocation data is busy. Check request status before retrying."), 503
    finally:
        conn.close()


@app.route("/api/live/intent", methods=["GET", "POST"])
def live_display_intent():
    ident = _operator_display_identity()
    if not ident:
        return jsonify(ok=False, error="An authenticated counter operator is required."), 403
    counter = ident["counter_id"]
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='500ms'")
            key = None
            if request.method == "POST":
                import uuid
                body = request.get_json(silent=True) or {}
                try:
                    key = str(uuid.UUID(str(body.get("request_id", ""))))
                    revision = body["expected_revision"]
                    if type(revision) is not int or revision < 0:
                        raise ValueError()
                except (ValueError, KeyError, TypeError):
                    return jsonify(ok=False, error="Provide a UUID and integer expected_revision."), 400
                cur.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s,7319))", (key,))
                if not cur.fetchone()[0]:
                    return jsonify(ok=False, error="Request already processing; reconcile it instead."), 409
                cur.execute("SELECT 1 FROM public.allocation_requests WHERE request_id=%s", (key,))
                if cur.fetchone():
                    return jsonify(ok=False, error="An existing request cannot reclaim display focus."), 409
            cur.execute("INSERT INTO public.allocation_counter_intents(counter_id,request_id) VALUES (%s,NULL) "
                        "ON CONFLICT DO NOTHING", (counter,))
            cur.execute("SELECT revision FROM public.allocation_counter_intents WHERE counter_id=%s FOR UPDATE", (counter,))
            current = cur.fetchone()[0]
            if key:
                if current != revision:
                    return jsonify(ok=False, error="A newer counter action superseded this scan."), 409
                cur.execute("UPDATE public.allocation_counter_intents SET request_id=%s, revision=revision+1, "
                            "published_version=NULL WHERE counter_id=%s RETURNING revision", (key, counter))
                current = cur.fetchone()[0]
        conn.commit()
        return _no_store_response(jsonify(ok=True, counter_id=counter, revision=current))
    finally:
        conn.close()


def _sync_waiting_counter_display(cur, counter_id, payment_id, source_request_id, booking, given, waiting):
    """Update original counter display on auto-clearance ONLY if still showing the same group and generation."""
    if not counter_id or counter_id not in VALID_COUNTERS:
        return None
    cur.execute(
        "SELECT state, payment_id FROM public.counter_displays WHERE counter_id = %s FOR UPDATE",
        (int(counter_id),),
    )
    row = cur.fetchone()
    if not row or row[0] != "ALLOTTED" or row[1] != payment_id:
        return None
    cur.execute(
        "SELECT request_id FROM public.allocation_counter_intents WHERE counter_id = %s FOR UPDATE",
        (int(counter_id),),
    )
    intent_row = cur.fetchone()
    if intent_row and intent_row[0] and source_request_id and intent_row[0] != source_request_id:
        return None
    payload = _build_live_display_payload(booking, given, waiting=waiting)
    cur.execute(
        "UPDATE public.counter_displays SET payload_json = %s, "
        "version = COALESCE(version, 1) + 1, updated_at = NOW() "
        "WHERE counter_id = %s AND state = 'ALLOTTED' AND payment_id = %s "
        "RETURNING version",
        (json.dumps(payload), int(counter_id), payment_id),
    )
    ver_row = cur.fetchone()
    return int(ver_row[0]) if ver_row else None


def _sync_counter_display_on_room_change(cur, pid, booking, given):
    """If an allotment is currently displayed on any counter, update or clear it atomically."""
    pids = group_pids_of(cur, pid)
    ph = ", ".join(["%s"] * len(pids))
    cur.execute(
        f"SELECT counter_id FROM public.counter_displays "
        f"WHERE state = 'ALLOTTED' AND payment_id IN ({ph})",
        tuple(pids),
    )
    cids = [int(r[0]) for r in cur.fetchall()]
    if not cids:
        return
    wait_entry = waiting_list.get_waiting_entry(cur, pid)
    has_pending_wait = bool(wait_entry and (wait_entry["remaining_males"] > 0 or wait_entry["remaining_females"] > 0))
    if given or has_pending_wait:
        payload_json = json.dumps(_build_live_display_payload(booking, given, waiting=wait_entry))
        for cid in cids:
            cur.execute(
                "UPDATE public.counter_displays SET payload_json = %s, "
                "version = COALESCE(version, 1) + 1, updated_at = NOW() WHERE counter_id = %s",
                (payload_json, cid),
            )
    else:
        for cid in cids:
            cur.execute(
                "UPDATE public.counter_displays SET state = 'WAITING', payment_id = NULL, "
                "payload_json = NULL, version = COALESCE(version, 1) + 1, updated_at = NOW() "
                "WHERE counter_id = %s",
                (cid,),
            )


def _apply_allocation_transfer_tx(cur, snapshot, edited_at_ms, timer=None):
    """Apply a complete Allocations-worksheet transfer inside the caller's lock/tx.

    The snapshot was fetched outside this transaction (no DB lock is held during
    the Google Sheets request). Every occupancy, log, history and display update
    below commits atomically with the allocation rows.
    """
    original = snapshot.get("records") or []
    if dr.enabled() and dr.state(cur)["mode"] == "NORMAL":
        current = _dr_db_image(cur)
        base = dr.baseline(cur,"allocations")
        observed_map = sheets_sync._normalized_allocation_map(original)
        observed = dr.allocation_image(observed_map)
        if base is None or len(original) != len(observed_map):
            return {"ok":False,"error":"Missing allocation baseline or ambiguous room identifiers."}
        confirmed = {(r["Hostel Name"],room_id(r["Room Number"])) for r in original
                     if str(r.get("Confirm Delete") or "").strip().upper()=="DELETE"}
        try:
            merged = dr.merge_allocations(base,current,observed,confirmed)
        except ValueError as exc:
            return {"ok":False,"error":str(exc)}
        snapshot = {"records":[dict(zip(sheets_sync.ALLOC_HEADERS,row)) for row in merged]}
        occupied = {(r[0],r[1]) for r in merged}
        snapshot["records"].extend({"Hostel Name":h,"Room Number":n,"Confirm Delete":"DELETE"}
                                   for h,n in confirmed-occupied)
    else:
        observed = None
    if dr.enabled():
        cur.execute("SAVEPOINT validate_transfer")
    res = sheets_sync.apply_allocation_sheet_snapshot(
        cur, snapshot.get("records") or [], edited_at_ms=edited_at_ms
    )
    if dr.enabled() and res.get("ok") and not res.get("skipped_older"):
        bad = dr.group_errors(cur)
        if bad:
            cur.execute("ROLLBACK TO SAVEPOINT validate_transfer")
            return {"ok":False,"errors":[{"error":"Incomplete or duplicate group beds","leaders":bad}]}
        if observed is not None:
            dr.save(cur,"allocations",observed)
    if timer is not None:
        timer.mark("apply_alloc_snapshot")
    if res.get("skipped_older") or not res.get("changed"):
        return res

    for leader_pid in res.get("affected_leaders") or []:
        booking = find_booking_by_email(cur, leader_pid)
        if not booking:
            continue
        leader_pid = booking["payment_id"]
        given = rooms_of(cur, leader_pid)
        upsert_allotment_log(cur, booking, given, note="Manual spreadsheet transfer")
        _sync_counter_display_on_room_change(cur, leader_pid, booking, given)

    for move in res.get("moved") or []:
        summary = ", ".join(move.get("from") or []) or "(new)"
        cur.execute(
            "INSERT INTO public.allotment_history (payment_id, action, rooms_summary, note) "
            "VALUES (%s, %s, %s, %s)",
            (
                find_booking_by_email(cur, move["email"])["payment_id"],
                "sheet_transfer",
                f"{summary} -> {move.get('to') or ''}",
                "Manual spreadsheet transfer",
            ),
        )

    bump_allotments_version(cur)
    if sheets_sync.is_configured():
        sheets_sync.enqueue_outbox_batch(cur, [("allocations", None), ("allotted_rooms", None)])
    if timer is not None:
        timer.mark("alloc_logs_display_outbox")
    return res


def _clear_all_counter_displays(cur):
    cur.execute(
        "UPDATE public.counter_displays "
        "SET state = 'WAITING', payment_id = NULL, payload_json = NULL, "
        "version = COALESCE(version, 1) + 1, updated_at = NOW()"
    )


@app.route("/desk/login", methods=["GET", "POST"])
def desk_login():
    if session.get("desk_auth"):
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        if _is_rate_limited("desk_login", max_hits=5, window_sec=300, record_hit=False):
            return render_template("login.html", error="Too many failed attempts. Try again in 5 minutes."), 429
        account = request.form.get("account") or request.form.get("username") or "admin"
        pwd = request.form.get("password", "")
        ident = _verify_account_credentials(account, pwd)
        if ident is not None:
            session["desk_auth"] = True
            session["role"] = ident["role"]
            session["counter_id"] = ident["counter_id"]
            session["username"] = ident["username"]
            return redirect(url_for("index"))
        _is_rate_limited("desk_login", max_hits=5, window_sec=300, record_hit=True)
        error = "Incorrect desk password." if str(account).strip().lower() in ("", "admin") else "Incorrect account or password."
    return render_template("login.html", error=error)


@app.route("/desk/logout", methods=["GET", "POST"])
def desk_logout():
    session.pop("desk_auth", None)
    session.pop("role", None)
    session.pop("counter_id", None)
    session.pop("username", None)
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
        wait_entry = waiting_list.get_waiting_entry(cur, check_pid)
        has_pending_wait = bool(wait_entry and (wait_entry["remaining_males"] > 0 or wait_entry["remaining_females"] > 0))
        if has_pending_wait:
            status = "PARTIALLY_ALLOTTED" if given else "WAITING"
        elif given:
            status = "FULLY_ALLOTTED"
        else:
            status = "NOT_ALLOTTED"
        allotted = bool(given)
        members = []
        if allotted:
            leader_booking = find_booking(cur, check_pid) if check_pid != booking["payment_id"] else booking
            members = member_list(given, check_pid, leader_booking["males"], leader_booking["females"])

        return jsonify(
            ok=True,
            allotted=allotted,
            status=status,
            waiting=wait_entry,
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
@allocation_recovery.coordinated(
    lambda: psycopg.connect(os.environ.get("RECOVERY_DATABASE_URL") or DATABASE_URL, connect_timeout=5), get_auth_identity,
    normalize_email, lambda cur, data: _hydrate_allocation_receipt(cur, data))
def scan():
    timer = _RequestTimer("scan")
    email = normalize_email((request.get_json(silent=True) or {}).get("email", ""))
    pid = email
    if not pid:
        return jsonify(ok=False, error="Enter or scan a registered email."), 400

    conn = get_conn()
    try:
        booking = find_booking_by_email(conn.cursor(), email)
        if not booking:
            return jsonify(ok=False, error="Registered email not found."), 404
        pid = booking["payment_id"]
    finally:
        conn.close()

    existing_display = _scan_existing_display(pid)
    if existing_display is not None:
        return existing_display

    # Fail-closed Room eligibility validation (Bed/Capacity/Cleaning/Lock) before locking, capped at 8s.
    val_res = sheets_sync.validate_rooms_from_sheet(get_conn, max_age=3.0, total_timeout=8.0)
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
            g.dr_generation = val_res.get("generation")
            lock_for_allotment(cur)
            timer.mark("lock_wait")

            receipt = _request_receipt(cur, pid)
            if receipt is not None:
                conn.rollback()
                return receipt
            booking = find_booking(cur, pid)
            timer.mark("lookup")
            if not booking:
                conn.rollback()
                return jsonify(ok=False, error=f"Registered email '{email}' not found in Registrations.")

            if booking["locked"]:
                leader = booking["merged_into"]
                conn.rollback()
                return jsonify(
                    ok=False, locked=True, booking=booking,
                    error=f"This QR is LOCKED (merged into {leader['payment_id']} - {leader['name']}). "
                          f"Scan {leader['payment_id']} instead.",
                )

            # Already allotted or already in priority waiting list?
            existing = rooms_of(cur, pid)
            existing_wait = waiting_list.get_waiting_entry(cur, pid)
            if existing or (existing_wait and (existing_wait["remaining_males"] > 0 or existing_wait["remaining_females"] > 0)):
                if _intentional_lookup() and (existing or (existing_wait and (existing_wait["remaining_males"] > 0 or existing_wait["remaining_females"] > 0))):
                    result = _existing_display_details(cur, booking)
                    conn.commit()
                    return _no_store_response(jsonify(result))
                if existing:
                    occupant_details(cur, existing)
                wait_summary = waiting_list.active_waiting_summary(cur)
                conn.rollback()
                return jsonify(ok=False, already=True,
                               error=("This QR is ALREADY in the priority waiting list." if not existing else "This QR is ALREADY allotted. No new rooms given."),
                               booking=booking, rooms=existing,
                               waiting=existing_wait, waiting_summary=wait_summary,
                               members=member_list(existing, pid, booking["males"], booking["females"]) if existing else [])

            if booking["own_males"] < 0 or booking["own_females"] < 0 or any(
                m["males"] < 0 or m["females"] < 0 for m in booking.get("merged_members") or []
            ):
                conn.rollback()
                return jsonify(ok=False, error="Invalid registration: negative participant count is not allowed.", booking=booking), 400

            if booking["males"] + booking["females"] == 0:
                conn.rollback()
                return jsonify(ok=False, error="Booking has 0 males and 0 females.", booking=booking)

            if waiting_list.has_active_waiting(cur):
                wait_summary = waiting_list.active_waiting_summary(cur)
                conn.rollback()
                return jsonify(
                    ok=False, waiting_paused=True, waiting_summary=wait_summary, booking=booking,
                    error="New allotments paused. Clearing priority waiting list.",
                ), 409

            # Plan as many eligible beds as possible per gender; place remainder on waiting list.
            plans = []
            for gender, n in (("Boys", booking["males"]), ("Girls", booking["females"])):
                if n == 0:
                    continue
                p, feasible = plan_gender_partial(load_rooms(cur, gender), n)
                if p and feasible > 0:
                    plans.append((gender, p))

            for gender, p in plans:
                write_group_plan(cur, p, booking, gender)
            given = rooms_of(cur, pid)
            allot_m, allot_f = waiting_list.count_allotted_by_gender(given)
            is_partial_or_waiting = (allot_m < booking["males"] or allot_f < booking["females"])
            wait_entry = None
            if is_partial_or_waiting:
                wait_entry = waiting_list.upsert_waiting_entry(
                    cur, booking, allot_m, allot_f, request_id=timer.req_id
                )
                history_id = upsert_allotment_log(
                    cur, booking, given, note=wait_entry["status"],
                    action="partial_allot" if given else "waitlist_join",
                )
                sig = waiting_list.state_signature(booking, given, wait_entry)
                if allocation_emails.enqueue_safely(cur, booking, given, history_id, waiting=wait_entry, state_sig=sig):
                    waiting_list.mark_email_signature(cur, pid, sig)
            else:
                history_id = upsert_allotment_log(cur, booking, given)
                allocation_emails.enqueue_safely(cur, booking, given, history_id)
                allocation_whatsapp.enqueue_safely(cur, booking, given, history_id)

            bump_allotments_version(cur)
            ident = getattr(g, "auth_identity", None) or get_auth_identity()
            live_cid = ident["counter_id"] if ident and ident.get("counter_id") in VALID_COUNTERS else None
            live_ver = _publish_counter_display(cur, live_cid, pid, booking, given, waiting=wait_entry) if live_cid else None
            if sheets_sync.is_configured() and given:
                sheets_sync.enqueue_outbox_batch(cur, [("allocations", None), ("allotted_rooms", None)])
            timer.mark("db_write")
            if given:
                occupant_details(cur, given)
            _save_scan_receipt(cur, booking, given, live_cid, live_ver)
            wait_summary = waiting_list.active_waiting_summary(cur)
            conn.commit()
            timer.mark("commit")
            timer.log(200)

            if given:
                sheets_sync.wake_outbox_worker(get_conn)

            return jsonify(
                ok=True,
                allotment_status=(wait_entry["status"] if wait_entry else "FULLY_ALLOTTED"),
                waiting=wait_entry,
                waiting_summary=wait_summary,
                booking=booking,
                rooms=given,
                members=member_list(given, pid, booking["males"], booking["females"]) if given else [],
                live_counter_id=live_cid,
                live_version=live_ver,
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

    return run_endpoint_tx(_tx, f"scan({pid})")


@app.get("/api/stats")
def stats():
    sheets_sync.pull_sheet_to_db(get_conn, force=False, min_interval=sheets_sync.STATS_SYNC_INTERVAL_SEC)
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
            'AND COALESCE(r."Bed", 0) > 0'
        )
        cap_expr = (
            'CASE WHEN r."Capacity" <= COALESCE(r."Bed", 0) AND r."Capacity" <= 5 '
            'THEN (CASE WHEN r."Capacity" < 0 THEN 0 ELSE r."Capacity" END) '
            'WHEN COALESCE(r."Bed", 0) <= 5 '
            'THEN (CASE WHEN COALESCE(r."Bed", 0) < 0 THEN 0 ELSE COALESCE(r."Bed", 0) END) '
            'ELSE 5 END'
        )
        used_expr = (
            '(CASE WHEN a."Mem 1" IS NOT NULL AND a."Mem 1" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 2" IS NOT NULL AND a."Mem 2" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 3" IS NOT NULL AND a."Mem 3" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 4" IS NOT NULL AND a."Mem 4" <> \'\' THEN 1 ELSE 0 END '
            '+ CASE WHEN a."Mem 5" IS NOT NULL AND a."Mem 5" <> \'\' THEN 1 ELSE 0 END)'
        )
        prio_expr = '(CASE WHEN COALESCE(r."Bed", 0) >= r."Capacity" THEN 1 ELSE 2 END)'
        free_expr = '(CASE WHEN eff_cap > used_cnt THEN eff_cap - used_cnt ELSE 0 END)'
        cur.execute(
            f'SELECT htype, COALESCE(SUM(eff_cap), 0), '
            f'COALESCE(SUM({free_expr}), 0), '
            f'COALESCE(SUM(CASE WHEN prio = 1 THEN {free_expr} ELSE 0 END), 0), '
            f'COALESCE(SUM(CASE WHEN prio = 2 THEN {free_expr} ELSE 0 END), 0) '
            f'FROM (SELECT r."Hostel Type" AS htype, ({cap_expr}) AS eff_cap, ({used_expr}) AS used_cnt, ({prio_expr}) AS prio '
            f'FROM Rooms r LEFT JOIN Allocations a '
            f'ON a."Hostel Name" = r."Hostel Name" AND a."Room Number" = r."Room Number" '
            f'WHERE r."Hostel Type" IN (\'Boys\', \'Girls\'){where_ready}) sub '
            f'GROUP BY htype'
        )
        out = {
            "Boys": {"total_beds": 0, "free_beds": 0, "priority_1_free_beds": 0, "priority_2_free_beds": 0},
            "Girls": {"total_beds": 0, "free_beds": 0, "priority_1_free_beds": 0, "priority_2_free_beds": 0},
        }
        for htype, total_beds, free_beds, p1_free, p2_free in cur.fetchall():
            out[htype] = {
                "total_beds": int(total_beds or 0),
                "free_beds": int(free_beds or 0),
                "priority_1_free_beds": int(p1_free or 0),
                "priority_2_free_beds": int(p2_free or 0),
            }
        if dr.enabled():
            out["recovery"] = dr.state(cur)
        out["waiting"] = waiting_list.active_waiting_summary(cur)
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
    if dr.enabled() and getattr(g, "dr_request_id", None):
        resp.headers["X-Request-ID"] = g.dr_request_id
    """Allow mobile app / WebView builds to call /api/* endpoints and attach timing headers."""
    if request.path.startswith("/api/"):
        resp.vary.add("Origin")
        origin = request.headers.get("Origin")
        if origin and _trusted_browser_origin(origin):
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Request-ID, If-None-Match"
            resp.headers["Access-Control-Expose-Headers"] = "X-Request-ID, X-Response-Time-Ms, ETag, Content-Disposition"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Credentials"] = "true"
    timer = getattr(g, "req_timer", None)
    if timer is not None:
        resp.headers["X-Request-ID"] = timer.req_id
        resp.headers["X-Response-Time-Ms"] = str(timer.total_ms())
    return resp


@app.route("/api/app/desk-login", methods=["POST", "OPTIONS"])
def app_desk_login():
    """Authenticate an operator or admin from the mobile app and issue a signed Bearer token."""
    if request.method == "OPTIONS":
        return ("", 204)
    if _is_rate_limited("app_desk_login", max_hits=5, window_sec=300, record_hit=False):
        return jsonify(ok=False, error="Too many failed login attempts. Try again in 5 minutes."), 429
    body = request.get_json(silent=True) or {}
    account = body.get("account") or body.get("username") or body.get("counter") or "admin"
    password = str(body.get("password") or "")
    ident = _verify_account_credentials(account, password)
    if ident is None:
        _is_rate_limited("app_desk_login", max_hits=5, window_sec=300, record_hit=True)
        return jsonify(ok=False, error="Incorrect account or password."), 401
    token = issue_operator_token(role=ident["role"], counter_id=ident["counter_id"], username=ident["username"])
    return jsonify(
        ok=True,
        token=token,
        role=ident["role"],
        counter_id=ident["counter_id"],
        username=ident["username"],
    )


@app.route("/api/app/me", methods=["GET", "OPTIONS"])
def app_me():
    if request.method == "OPTIONS":
        return ("", 204)
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if ident is None:
        return jsonify(ok=False, error="Unauthorized"), 401
    return jsonify(ok=True, **ident)


@app.get("/api/frontend/bootstrap")
def frontend_bootstrap():
    """Replace identity and feature values injected into the current Jinja desk."""
    ident = g.auth_identity
    return _no_store_response(jsonify(ok=True, **ident, features={"disaster_recovery": dr.enabled()}))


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
    """Return full app status for a booking (QR payload, group info, and allotment/waiting if any)."""
    pid = booking["payment_id"]
    # If this user was merged into a leader, check if the leader's group has been allotted.
    check_pid = booking["merged_into"]["payment_id"] if booking["locked"] else pid
    given = rooms_of(cur, check_pid)
    wait_entry = waiting_list.get_waiting_entry(cur, check_pid)
    wait_summary = waiting_list.active_waiting_summary(cur)
    allotted = bool(given)
    members = []
    if allotted:
        occupant_details(cur, given)
        leader_booking = find_booking(cur, check_pid) if check_pid != pid else booking
        members = member_list(given, check_pid, leader_booking["males"], leader_booking["females"])
    return jsonify(
        ok=True,
        booking=booking,
        allotted=allotted,
        rooms=given,
        members=members,
        waiting=wait_entry,
        waiting_summary=wait_summary,
    )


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
        sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False)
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
        sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False)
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
            leader_wait = waiting_list.get_waiting_entry(cur, leader_pid)
            if leader_wait and (leader_wait["remaining_males"] > 0 or leader_wait["remaining_females"] > 0):
                conn.rollback()
                return jsonify(ok=False, error="Your group is in the priority waiting list; cannot merge additional members."), 400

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
            member_wait = waiting_list.get_waiting_entry(cur, member_pid)
            if member_wait and (member_wait["remaining_males"] > 0 or member_wait["remaining_females"] > 0):
                conn.rollback()
                return jsonify(ok=False, error=f"QR '{member_pid}' is in the priority waiting list and cannot be merged."), 400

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
    """Find a participant using a registered email or existing email QR."""
    if isinstance(item, dict):
        item = item.get("email") or item.get("code") or item.get("query") or ""
    email = normalize_email(item)
    return (find_booking_by_email(cur, email), email) if email else (None, "")


@app.route("/api/app/lookup", methods=["POST", "OPTIONS"])
@allocation_recovery.coordinated(
    lambda: psycopg.connect(os.environ.get("RECOVERY_DATABASE_URL") or DATABASE_URL, connect_timeout=5), get_auth_identity,
    normalize_pid, lambda cur, data: _hydrate_allocation_receipt(cur, data))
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
        if body.get("display_intent") and not _intentional_lookup():
            return jsonify(ok=False, error="A registered operator intent and matching X-Request-ID are required."), 400
        if _intentional_lookup():
            cur.execute("SET LOCAL lock_timeout='500ms'")
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
            allocation_recovery.fence(cur)
        booking, ident = _resolve_booking_by_input(cur, body)
        timer.mark("lookup")
        if not ident:
            timer.log(400)
            return jsonify(ok=False, error="Enter or scan a registered email."), 400
        if not booking:
            timer.log(404)
            return jsonify(ok=False, error=f"No registration found for '{ident}'."), 404
        resp = _app_booking_payload(cur, booking)
        if _intentional_lookup():
            result = _existing_display_details(cur, booking)
            if result:
                # Preserve the Android booking field, including scanned merged
                # members; add the leader as an optional display-specific field.
                data = resp.get_json()
                data.update(live_counter_id=result["live_counter_id"], live_version=result["live_version"],
                            display_booking=result["booking"])
                resp = jsonify(data)
                conn.commit()
        resp.headers["Cache-Control"] = "no-store"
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
@allocation_recovery.coordinated(
    lambda: psycopg.connect(os.environ.get("RECOVERY_DATABASE_URL") or DATABASE_URL, connect_timeout=5), get_auth_identity,
    normalize_pid, lambda cur, data: _hydrate_allocation_receipt(cur, data))
def app_allot():
    """Allot rooms for a leader (by QR/Payment ID or email) + optional extra groups to merge."""
    if request.method == "OPTIONS":
        return ("", 204)
    timer = _RequestTimer("app_allot")
    g.req_timer = timer
    body = request.get_json(silent=True) or {}
    leader_input = body.get("leader") or {
        "code": body.get("code") or "",
        "email": body.get("leader_email") or "",
        "query": body.get("query") or "",
    }
    members_input = body.get("members") or []
    note = str(body.get("note") or "").strip() or None

    # Fail-closed Room eligibility validation (Bed/Capacity/Cleaning/Lock) before locking, capped at 8s.
    sheet_started = time.perf_counter()
    val_res = sheets_sync.validate_rooms_from_sheet(get_conn, max_age=3.0, total_timeout=8.0)
    timer.mark_stage("sheet_validation_ms", sheet_started)
    timer.mark("sheet_val")
    if not val_res.get("ok", True):
        timer.log(503)
        return jsonify(ok=False, retryable=True, error=val_res.get("error") or "Cannot verify room status with Google Sheets."), 503

    def _tx():
        conn = None
        try:
            connection_started = time.perf_counter()
            conn = get_conn()
            cur = conn.cursor()
            timer.mark_stage("database_connection_ms", connection_started)
            timer.mark("db_conn")
            g.dr_generation = val_res.get("generation")
            lock_started = time.perf_counter()
            lock_for_allotment(cur)
            timer.mark_stage("lock_waiting_ms", lock_started)
            timer.mark("lock_wait")

            lookup_started = time.perf_counter()
            leader, leader_ident = _resolve_booking_by_input(cur, leader_input)
            booking_lookup_ms = time.perf_counter() - lookup_started
            if not leader_ident:
                conn.rollback()
                return jsonify(ok=False, error="Leader registered email is required."), 400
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
            receipt = _request_receipt(cur, leader_pid)
            if receipt is not None:
                conn.rollback()
                return receipt
            existing = rooms_of(cur, leader_pid)
            existing_wait = waiting_list.get_waiting_entry(cur, leader_pid)
            if existing or (existing_wait and (existing_wait["remaining_males"] > 0 or existing_wait["remaining_females"] > 0)):
                if existing:
                    occupant_details(cur, existing)
                wait_summary = waiting_list.active_waiting_summary(cur)
                conn.rollback()
                return jsonify(
                    ok=False, already=True, booking=leader, rooms=existing,
                    waiting=existing_wait, waiting_summary=wait_summary,
                    members=member_list(existing, leader_pid, leader["males"], leader["females"]) if existing else [],
                    error=(f"Leader '{leader_pid}' is ALREADY in the priority waiting list." if not existing else f"Leader '{leader_pid}' is ALREADY allotted rooms."),
                ), 409

            if waiting_list.has_active_waiting(cur):
                wait_summary = waiting_list.active_waiting_summary(cur)
                conn.rollback()
                timer.log(409)
                return jsonify(
                    ok=False, waiting_paused=True, waiting_summary=wait_summary, booking=leader,
                    error="New allotments paused. Clearing priority waiting list.",
                ), 409

            # Merge any additional groups scanned/added by QR or email
            affected_pids = []
            seen_pids = {leader_pid}
            merge_started = time.perf_counter()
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

            # Reload after the optional merges so both single and merged-group
            # allocations always use an initialized, transaction-current booking.
            booking = find_booking(cur, leader_pid)
            booking_lookup_ms += time.perf_counter() - merge_started
            timer.mark("lookup_merge")
            timer.stage_totals["booking_lookup_ms"] = round(booking_lookup_ms * 1000, 2)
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

            algorithm_started = time.perf_counter()
            plans = []
            for gender, n in (("Boys", booking["males"]), ("Girls", booking["females"])):
                if n == 0:
                    continue
                p, feasible = plan_gender_partial(load_rooms(cur, gender), n)
                if p and feasible > 0:
                    plans.append((gender, p))
            timer.mark("rooms_algo")
            timer.mark_stage("allocation_algorithm_ms", algorithm_started)

            writes_started = time.perf_counter()
            for gender, p in plans:
                write_group_plan(cur, p, booking, gender)

            given = rooms_of(cur, leader_pid)
            if given:
                occupant_details(cur, given)
            ident = getattr(g, "auth_identity", None) or get_auth_identity()
            live_cid = ident["counter_id"] if ident and ident.get("counter_id") in VALID_COUNTERS else None
            allot_m, allot_f = waiting_list.count_allotted_by_gender(given)
            is_partial_or_waiting = (allot_m < booking["males"] or allot_f < booking["females"])
            wait_entry = None
            if is_partial_or_waiting:
                wait_entry = waiting_list.upsert_waiting_entry(
                    cur, booking, allot_m, allot_f,
                    counter_id=live_cid, request_id=timer.req_id, note=note,
                )
                history_id = upsert_allotment_log(
                    cur, booking, given, note=note or wait_entry["status"],
                    action="partial_allot" if given else "waitlist_join",
                )
                sig = waiting_list.state_signature(booking, given, wait_entry)
                if allocation_emails.enqueue_safely(cur, booking, given, history_id, waiting=wait_entry, state_sig=sig):
                    waiting_list.mark_email_signature(cur, leader_pid, sig)
            else:
                history_id = upsert_allotment_log(cur, booking, given, note=note)
                allocation_emails.enqueue_safely(cur, booking, given, history_id)
                allocation_whatsapp.enqueue_safely(cur, booking, given, history_id)
            bump_allotments_version(cur)
            display_started = time.perf_counter()
            live_ver = _publish_counter_display(cur, live_cid, leader_pid, booking, given, waiting=wait_entry) if live_cid else None
            live_publication_ms = round((time.perf_counter() - display_started) * 1000, 2) if live_ver else 0.0
            enqueue_started = time.perf_counter()
            if sheets_sync.is_configured() and (given or affected_pids):
                outbox_jobs = []
                if affected_pids:
                    outbox_jobs.append(("registrations", affected_pids))
                if given:
                    outbox_jobs.append(("allocations", None))
                    outbox_jobs.append(("allotted_rooms", None))
                sheets_sync.enqueue_outbox_batch(cur, outbox_jobs)
            outbox_enqueue_ms = time.perf_counter() - enqueue_started
            timer.mark("db_write")
            timer.mark_stage("database_writes_ms", writes_started)
            timer.stage_totals["live_display_publication_ms"] = live_publication_ms
            timer.stage_totals["notification_outbox_enqueue_ms"] = round(
                timer.stage_totals["database_writes_ms"] - live_publication_ms - outbox_enqueue_ms, 2)
            timer.stage_totals["sheet_outbox_enqueue_ms"] = round(outbox_enqueue_ms * 1000, 2)
            _save_scan_receipt(cur, booking, given, live_cid, live_ver)
            wait_summary = waiting_list.active_waiting_summary(cur)
            commit_started = time.perf_counter()
            conn.commit()
            timer.mark_stage("commit_ms", commit_started)
            timer.mark("commit")

            timer.response_started = time.perf_counter()
            if given or affected_pids:
                sheets_sync.wake_outbox_worker(get_conn)
            payload = dict(
                ok=True,
                allotment_status=(wait_entry["status"] if wait_entry else "FULLY_ALLOTTED"),
                waiting=wait_entry,
                waiting_summary=wait_summary,
                booking=booking,
                rooms=given,
                members=member_list(given, leader_pid, booking["males"], booking["females"]) if given else [],
                live_counter_id=live_cid,
                live_version=live_ver,
                request_id=timer.req_id,
                timing_ms=timer.total_ms(),
                timing_diagnostics=timer.diagnostics(),
            )
            response = jsonify(payload)
            response = timer.finish_response_diagnostics(response)
            timer.mark("response_prep")
            timer.log(200)
            return response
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


def _request_receipt(cur, payment_id):
    allocation_recovery.fence(cur)
    key = request.headers.get("X-Request-ID") or getattr(g, "dr_request_id", None)
    if getattr(g, "allocation_operation", None):
        # Honor committed pre-upgrade tombstones, even if rooms were reset later.
        cur.execute("SELECT 1 FROM public.dr_requests WHERE endpoint=%s AND request_id=%s", (request.endpoint, key))
        if not cur.fetchone():
            return None
    if not key:
        return None
    if len(key) > 200:
        return jsonify(ok=False,error="Request ID too long."),400
    fingerprint = hashlib.sha256(json.dumps(request.get_json(),sort_keys=True).encode()).hexdigest()
    cur.execute("INSERT INTO public.dr_requests(endpoint,request_id,fingerprint,payment_id) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING payment_id",
                (request.endpoint,key,fingerprint,payment_id))
    if cur.fetchone():
        return None
    cur.execute("SELECT payment_id,fingerprint,response FROM public.dr_requests WHERE endpoint=%s AND request_id=%s",
                (request.endpoint,key))
    pid, previous, response = cur.fetchone()
    if fingerprint != previous:
        return jsonify(ok=False,error="Request ID was used for another allotment."),409
    if response:
        return jsonify(room_payload(response))
    return jsonify(ok=False,already=True,committed=True,payment_id=pid,rooms=rooms_of(cur,pid),
                   request_id=key,error="Previously committed; current rooms shown."),409


def _save_scan_receipt(cur, booking, given, live_cid, live_ver):
    key = request.headers.get("X-Request-ID")
    if key:
        response = dict(ok=True, booking=booking, rooms=given,
                        members=member_list(given, booking["payment_id"], booking["males"], booking["females"]),
                        live_counter_id=live_cid, live_version=live_ver)
        if getattr(g, "allocation_operation", None):
            allocation_recovery.commit_result(cur, response, booking["payment_id"])
        else:
            cur.execute("UPDATE public.dr_requests SET response=%s::jsonb WHERE endpoint=%s AND request_id=%s",
                        (json.dumps(allocation_recovery.without_secrets(response), default=str), request.endpoint, key))


def _hydrate_allocation_receipt(cur, data):
    if not data:
        return None
    result = dict(data)
    pid = result.get("booking", {}).get("payment_id")
    booking = find_booking(cur, pid) if pid else None
    current = rooms_of(cur, pid) if booking else []
    signature = lambda rooms: sorted((str(r.get("hostel")), str(r.get("room")), int(r.get("mine", 0))) for r in rooms)
    if signature(current) != signature(result.get("rooms", [])):
        return dict(ok=False, committed=True, allocation_changed=True,
                    error="Allocation committed, but rooms changed since then. Ask the organizer to review current assignments.",
                    booking=booking, rooms=current)
    occupant_details(cur, current)
    result.update(booking=booking, rooms=current,
                  members=member_list(current, pid, booking["males"], booking["females"]) if booking else [],
                  recovered=True, live_version=None, live_counter_id=None)
    if result.get("lookup_payment_id"):
        scanned = find_booking(cur, result["lookup_payment_id"])
        if scanned:
            result.update(booking=scanned, display_booking=booking, allotted=bool(current))
    return result


@app.get("/api/allocation-requests/<request_id>")
def allocation_request_status(request_id):
    response = allocation_recovery.status(
        lambda: psycopg.connect(os.environ.get("RECOVERY_DATABASE_URL") or DATABASE_URL, connect_timeout=5),
        g.auth_identity, request_id, _hydrate_allocation_receipt)
    return _no_store_response(make_response(response))


@app.post("/api/allocation-requests/<request_id>/park")
def park_allocation_request(request_id):
    # Updating the counter intent prevents a delayed older request publishing
    # after the operator has moved to another participant. No allocation writes.
    body = request.get_json(silent=True) or {}
    try:
        import uuid
        request_id = str(uuid.UUID(request_id))
        fingerprint, payload = allocation_recovery.canonical("scan", body, normalize_email)
    except (ValueError, TypeError, AttributeError):
        return jsonify(error="Invalid request metadata"), 400
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='500ms'")
            cur.execute("SELECT owner,fingerprint FROM public.allocation_requests WHERE request_id=%s", (request_id,))
            row = cur.fetchone()
            if not row:
                cur.execute("INSERT INTO public.allocation_requests "
                            "(request_id,owner,endpoint,fingerprint,payment_id,counter_id,state,generation) "
                            "VALUES (%s,%s,'scan',%s,%s,%s,'UNKNOWN',0) ON CONFLICT DO NOTHING",
                            (request_id, allocation_recovery.owner(g.auth_identity), fingerprint,
                             payload["payment_id"], g.auth_identity.get("counter_id")))
                cur.execute("SELECT owner,fingerprint FROM public.allocation_requests WHERE request_id=%s", (request_id,))
                row = cur.fetchone()
            if row != (allocation_recovery.owner(g.auth_identity), fingerprint):
                return jsonify(error="Conflicting operator or request payload"), 409
            counter = g.auth_identity.get("counter_id")
            if counter in VALID_COUNTERS:
                cur.execute("UPDATE public.allocation_counter_intents SET request_id=NULL, revision=revision+1, published_version=NULL "
                            "WHERE counter_id=%s AND request_id=%s", (counter, request_id))
        conn.commit()
        return jsonify(ok=True)
    finally:
        conn.close()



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


@app.get("/api/registrations")
def list_registrations():
    """Page through the PostgreSQL registration roster for signed-in desk staff."""
    query = request.args.get("q", "").strip()[:100]
    page = max(1, request.args.get("page", 1, type=int) or 1)
    page_size = 50
    where = ""
    params = ()
    if query:
        pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where = (
            'WHERE (r."Payment ID" ILIKE %s ESCAPE \'\\\' OR r."Name" ILIKE %s ESCAPE \'\\\' '
            'OR COALESCE(r."Email", \'\') ILIKE %s ESCAPE \'\\\' '
            'OR COALESCE(r."Team Name", \'\') ILIKE %s ESCAPE \'\\\')'
        )
        params = (pattern,) * 4

    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute('SELECT COUNT(*), COALESCE(SUM("Total Males"), 0), '
                    'COALESCE(SUM("Total Females"), 0) FROM public.registrations')
        total_bookings, total_males, total_females = cur.fetchone()
        cur.execute('SELECT COUNT(*) FROM public.registrations r ' + where, params)
        filtered = cur.fetchone()[0]
        cur.execute(
            'SELECT r."Payment ID", r."Name", r."Email", r."Team Name", r."Phone", '
            'r."Total Males", r."Total Females", r."Ticket Type", r."Status", '
            'r."Registered At", r."QR Generated", r."Merged Into" '
            'FROM public.registrations r ' + where +
            ' ORDER BY r."Registered At" DESC NULLS LAST, r."Payment ID" DESC '
            'LIMIT %s OFFSET %s',
            params + (page_size, (page - 1) * page_size),
        )
        rows = cur.fetchall()
        cur.execute(
            'SELECT DISTINCT reg."Payment ID" FROM public.allocations a '
            'CROSS JOIN LATERAL unnest(ARRAY[a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5"]) '
            'AS member(email) JOIN Registrations reg ON reg."Email" = member.email'
        )
        occupied = {row[0] for row in cur.fetchall()}
        cur.execute('SELECT "Payment ID", "Merged Into" FROM public.registrations WHERE "Merged Into" IS NOT NULL')
        merged = {pid: parent for pid, parent in cur.fetchall()}
        allotted_roots = {merged.get(pid, pid) for pid in occupied}
        email_enabled = allocation_emails.configured()
        whatsapp_enabled = allocation_whatsapp.configured()
        email_statuses = {}
        whatsapp_statuses = {}
        if rows and (email_enabled or whatsapp_enabled):
            roots = list({merged.get(row[0], row[0]) for row in rows})
            if email_enabled:
                email_statuses = allocation_emails.statuses(cur, roots)
            if whatsapp_enabled:
                whatsapp_statuses = allocation_whatsapp.statuses(cur, roots)
        registrations = [{
            "payment_id": row[0], "name": row[1], "email": row[2], "team": row[3],
            "phone": row[4], "males": int(row[5]), "females": int(row[6]),
            "ticket_type": row[7], "status": row[8], "registered_at": _iso_utc(row[9]),
            "qr_generated": row[10], "merged_into": row[11],
            "allotted": (merged.get(row[0], row[0]) in allotted_roots),
            "email_notice": email_statuses.get(merged.get(row[0], row[0]))
            if email_enabled else None,
            "whatsapp_notice": whatsapp_statuses.get(merged.get(row[0], row[0]))
            if whatsapp_enabled else None,
        } for row in rows]
        conn.commit()
        return jsonify(ok=True, registrations=registrations, page=page, page_size=page_size,
                       filtered=filtered, total_bookings=total_bookings,
                       total_males=int(total_males), total_females=int(total_females),
                       email_configured=email_enabled,
                       whatsapp_configured=whatsapp_enabled)
    except Exception as exc:
        app.logger.exception("list_registrations failed")
        return jsonify(ok=False, error=f"Server error: {exc}"), 500
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/registrations/template.csv")
def registration_csv_template():
    body = io.StringIO()
    csv.writer(body).writerow(REG_CSV_HEADERS)
    return Response(body.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="registrations_template.csv"'})


@app.post("/api/registrations/upload")
def upload_registrations_csv():
    """Admin-only, all-or-nothing CSV upsert into the database."""
    if g.auth_identity["role"] != "admin":
        return jsonify(ok=False, error="Administrator access is required to upload registrations."), 403
    origin = request.headers.get("Origin")
    if origin and not _trusted_browser_origin(origin):
        return jsonify(ok=False, error="Upload must come from this dashboard."), 403
    file = request.files.get("file")
    if file is None or not (file.filename or "").lower().endswith(".csv"):
        return jsonify(ok=False, error="Choose a UTF-8 .csv file."), 400
    try:
        records = parse_registration_csv(file.stream.read(MAX_CSV_BYTES + 1))
    except CsvImportError as exc:
        return jsonify(ok=False, error=str(exc), errors=exc.errors), 400

    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
        result = upsert_registrations(cur, records)
        bump_allotments_version(cur)
        conn.commit()
        return jsonify(ok=True, rows=len(records), males=sum(r["males"] for r in records),
                       females=sum(r["females"] for r in records), **result)
    except CsvImportError as exc:
        if conn is not None:
            conn.rollback()
        return jsonify(ok=False, error=str(exc), errors=exc.errors), 409
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        app.logger.exception("upload_registrations_csv failed")
        return jsonify(ok=False, error=f"Import failed. No rows were saved: {exc}"), 500
    finally:
        if conn is not None:
            conn.close()


@app.post("/api/registrations/fix-manual")
def fix_manual_registrations_api():
    """Admin-only: sync Registrations green highlights and copy sorted list to Manual."""
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if ident and ident.get("role") != "admin":
        return jsonify(ok=False, error="Only administrators can run Fix."), 403
    body = request.get_json(silent=True) or {}
    check_only = bool(body.get("check_only", False))
    try:
        res = sheets_sync.fix_manual_registrations_sheet(get_conn, check_only=check_only)
        return jsonify(**res)
    except Exception as e:
        app.logger.exception("fix_manual_registrations_api failed")
        return jsonify(ok=False, error=str(e)), 500


def _bulk_allocate_one(get_conn, payment_id, mode, notifications="deferred"):
    """Allocate one still-pending leader using the canonical transactional writer."""
    conn = None
    token = bulk_allot.item_context()
    try:
        conn = get_conn()
        cur = conn.cursor()
        lock_for_allotment(cur)
        booking = find_booking(cur, payment_id)
        if not booking:
            conn.rollback()
            return {"status": "invalid", "error": "registration_missing"}
        if rooms_of(cur, payment_id):
            conn.rollback()
            return {"status": "existing", "participants": booking["males"] + booking["females"]}
        if waiting_list.has_active_waiting(cur):
            conn.rollback()
            return {"status": "paused", "error": "waiting_list_active"}
        plans = []
        for gender, n in (("Boys", booking["males"]), ("Girls", booking["females"])):
            if n:
                rooms = load_rooms(cur, gender)
                plan = plan_gender(rooms, n)
                if plan is None:
                    conn.rollback()
                    return {"status": "capacity", "error": f"insufficient_{gender.lower()}_capacity"}
                plans.append((gender, plan))
        for gender, plan in plans:
            write_group_plan(cur, plan, booking, gender)
        rooms = rooms_of(cur, payment_id)
        history_id = upsert_allotment_log(cur, booking, rooms)
        # Notification enqueue is independent and remains non-blocking.
        if notifications == "immediate":
            allocation_emails.enqueue_safely(cur, booking, rooms, history_id)
            allocation_whatsapp.enqueue_safely(cur, booking, rooms, history_id)
        bump_allotments_version(cur)
        if sheets_sync.is_configured():
            sheets_sync.enqueue_outbox_batch(cur, [("allocations", None), ("allotted_rooms", None)])
        conn.commit()
        return {"status": "allocated", "participants": booking["males"] + booking["females"], "history_id": history_id}
    except Exception:
        if conn is not None:
            try: conn.rollback()
            except Exception: pass
        raise
    finally:
        bulk_allot.reset_item_context(token)
        if conn is not None:
            conn.close()


@app.post("/api/admin/email/test")
def admin_test_email():
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if not ident or ident.get("role") != "admin":
        return jsonify(ok=False, error="Administrator access required."), 403
    if not allocation_emails.configured():
        return jsonify(ok=False, error="AWS SES email delivery is disabled or incomplete."), 409
    body = request.get_json(silent=True) or {}
    recipient = str(body.get("recipient") or "").strip()
    key = str(body.get("idempotency_key") or "").strip()
    if not allocation_emails.valid_recipient(recipient) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", key):
        return jsonify(ok=False, error="Provide recipient and an 8-64 character idempotency_key."), 400
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            snapshot = allocation_emails.build_snapshot(
                dict(name="Test Participant", team="AWS SES configuration test", payment_id="TEST-ONLY", booking_id="TEST-ONLY", males=1, females=0),
                [dict(hostel="Sample Hostel", room=101, type="Male", mine=1, password="REDACTED")],
            )
            cur.execute(
                "INSERT INTO public.allocation_email_outbox "
                "(event_key, payment_id, recipient, subject, body, status, provider, payload_json) "
                "VALUES (%s, %s, %s, %s, %s, 'pending', 'ses', %s::jsonb) "
                "ON CONFLICT (event_key) DO NOTHING",
                ("test:" + key, "TEST-ONLY", recipient, "[ADMIN TEST] " + allocation_emails.SUBJECT, "", json.dumps(snapshot)),
            )
        conn.commit()
        return jsonify(ok=True, event_key="test:" + key, status="queued"), 202
    except Exception:
        if conn is not None:
            conn.rollback()
        app.logger.error("Could not queue AWS SES test email")
        return jsonify(ok=False, error="Could not queue test email."), 503
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/admin/email/status")
def admin_email_status():
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if not ident or ident.get("role") != "admin":
        return jsonify(ok=False, error="Administrator access required."), 403
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            summary = allocation_emails.dashboard_summary(cur)
        return jsonify(ok=True, **summary)
    except Exception:
        app.logger.error("Could not load AWS SES email dashboard")
        return jsonify(ok=False, error="Could not load email status."), 503
    finally:
        if conn is not None:
            conn.close()


@app.post("/api/admin/email/pause")
def admin_email_pause():
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if not ident or ident.get("role") != "admin":
        return jsonify(ok=False, error="Administrator access required."), 403
    body = request.get_json(silent=True) or {}
    paused = bool(body.get("paused"))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO public.app_settings (key, value) VALUES ('email_delivery_paused', %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                ("true" if paused else "false",),
            )
        conn.commit()
        return jsonify(ok=True, paused=paused)
    except Exception:
        if conn is not None:
            conn.rollback()
        app.logger.error("Could not update email pause state")
        return jsonify(ok=False, error="Could not update email pause state."), 503
    finally:
        if conn is not None:
            conn.close()


@app.post("/api/admin/bulk-allot")
def start_bulk_allot():
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if not ident or ident.get("role") != "admin":
        return jsonify(ok=False, error="Only administrators can run Allot All."), 403
    body = request.get_json(silent=True) or {}
    if not body.get("password") or not hmac.compare_digest(str(body.get("password")), DESK_PASSWORD):
        return jsonify(ok=False, error="Administrator password required."), 403
    mode = body.get("mode", "standard")
    notifications = body.get("notifications", "deferred")
    if mode not in ("standard", "simple") or notifications not in ("immediate", "deferred"):
        return jsonify(ok=False, error="Invalid bulk allocation options."), 400
    conn = None
    try:
        # Refresh verified inventory before creating the durable job. The sync
        # helper owns its short-lived connection and existing safety rules.
        if sheets_sync.is_configured():
            sync_result = sheets_sync.pull_sheet_to_db(get_conn, force=True)
            if isinstance(sync_result, dict) and sync_result.get("synced") is False:
                return jsonify(ok=False, error=sync_result.get("reason") or "Verified inventory unavailable."), 503
        conn = get_conn(); cur = conn.cursor(); lock_for_allotment(cur)
        if waiting_list.has_active_waiting(cur):
            wait_summary = waiting_list.active_waiting_summary(cur)
            conn.rollback()
            return jsonify(
                ok=False, waiting_paused=True, waiting_summary=wait_summary,
                error="New allotments paused. Clearing priority waiting list.",
            ), 409
        snapshot = _manual_bulk_snapshot(cur)
        payment_ids = snapshot["payment_ids"]
        if not payment_ids:
            conn.rollback()
            return jsonify(ok=False, error="Manual worksheet contains no valid participant bookings."), 400
        job = bulk_allot.create_job(cur, mode, notifications, ident.get("username", "admin"), payment_ids)
        conn.commit()
        bulk_allot.start(get_conn, _bulk_allocate_one)
        return jsonify(ok=True, job_id=str(job[0]), request_id=job[1], **snapshot, total_groups=len(payment_ids))
    except Exception as exc:
        if conn is not None:
            try: conn.rollback()
            except Exception: pass
        return jsonify(ok=False, error="Bulk allocation is unavailable until its additive migration is applied.", detail=type(exc).__name__), 503
    finally:
        if conn is not None: conn.close()


def _manual_bulk_snapshot(cur):
    manual_ids = sheets_sync.read_manual_emails()
    payment_ids, seen = [], set()
    already, males, females = 0, 0, 0
    invalid = 0
    for raw_pid in manual_ids:
        pid = normalize_email(raw_pid)
        if not pid or pid in seen:
            continue
        booking = find_booking_by_email(cur, pid)
        if not booking:
            invalid += 1
            continue
        leader_pid = booking["merged_into"]["payment_id"] if booking["locked"] else booking["payment_id"]
        if leader_pid in seen:
            continue
        seen.add(leader_pid)
        leader = find_booking(cur, leader_pid) if leader_pid != booking["payment_id"] else booking
        if rooms_of(cur, leader_pid):
            already += 1
        else:
            payment_ids.append(leader_pid)
            males += leader["males"]
            females += leader["females"]
    return {"manual_rows": len(manual_ids), "already_allotted": already,
            "eligible_bookings": len(payment_ids), "required_males": males,
            "required_females": females, "invalid_rows": invalid,
            "payment_ids": payment_ids}


@app.post("/api/admin/bulk-allot/preview")
def bulk_allot_preview():
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if not ident or ident.get("role") != "admin":
        return jsonify(ok=False, error="Administrator access required."), 403
    body = request.get_json(silent=True) or {}
    if not body.get("password") or not hmac.compare_digest(str(body.get("password")), DESK_PASSWORD):
        return jsonify(ok=False, error="Administrator password required."), 403
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        lock_for_allotment(cur)
        snapshot = _manual_bulk_snapshot(cur)
        conn.rollback()
        snapshot.pop("payment_ids", None)
        return jsonify(ok=True, **snapshot)
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        return jsonify(ok=False, error=type(exc).__name__), 503
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/admin/bulk-allot/status")
def bulk_allot_status():
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if not ident or ident.get("role") != "admin":
        return jsonify(ok=False, error="Administrator access required."), 403
    conn = None
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT id,status,mode,notifications,total_groups,processed_groups,allocated_groups,allocated_participants,capacity_groups,invalid_groups,last_error,created_at,started_at,updated_at FROM public.bulk_allot_jobs ORDER BY created_at DESC LIMIT 1")
        row = cur.fetchone()
        if not row: return jsonify(ok=True, job=None)
        cur.execute("SELECT status, COUNT(*) FROM public.bulk_allot_items WHERE job_id=%s GROUP BY status", (row[0],))
        counts = dict(cur.fetchall())
        cur.execute("SELECT payment_id FROM public.bulk_allot_items WHERE job_id=%s AND status='pending' ORDER BY ordinal LIMIT 1", (row[0],))
        current = cur.fetchone()
        keys = ("id","status","mode","notifications","total_groups","processed_groups","allocated_groups","allocated_participants","capacity_groups","invalid_groups","last_error","created_at","started_at","updated_at")
        job = dict(zip(keys, [str(row[0]) if i == 0 else v for i,v in enumerate(row)]))
        job.update(failed=int(counts.get("failed", 0)), skipped=int(counts.get("invalid", 0) + counts.get("capacity", 0) + counts.get("existing", 0)),
                   remaining=int(counts.get("pending", 0)), current_payment_id=current[0] if current else None)
        if job["status"] in ("queued", "running"):
            bulk_allot.start(get_conn, _bulk_allocate_one)
        return jsonify(ok=True, job=job)
    except Exception as exc:
        return jsonify(ok=False, error=type(exc).__name__), 503
    finally:
        if conn is not None: conn.close()


@app.post("/api/admin/bulk-allot/control")
def bulk_allot_control():
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if not ident or ident.get("role") != "admin":
        return jsonify(ok=False, error="Administrator access required."), 403
    body = request.get_json(silent=True) or {}
    if not body.get("password") or not hmac.compare_digest(str(body.get("password")), DESK_PASSWORD):
        return jsonify(ok=False, error="Administrator password required."), 403
    action = body.get("action")
    if action == "release_notifications":
        conn = None
        try:
            conn = get_conn(); cur = conn.cursor()
            cur.execute("SELECT id FROM public.bulk_allot_jobs WHERE status='completed' AND notifications='deferred' ORDER BY created_at DESC LIMIT 1 FOR UPDATE")
            row = cur.fetchone()
            if not row:
                return jsonify(ok=False, error="No completed deferred job."), 404
            cur.execute("SELECT i.payment_id,i.history_id FROM public.bulk_allot_items i WHERE i.job_id=%s AND i.status='allocated'", (row[0],))
            for pid, history_id in cur.fetchall():
                booking = find_booking(cur, pid)
                rooms = rooms_of(cur, pid)
                if booking and rooms and history_id:
                    allocation_whatsapp.enqueue_safely(cur, booking, rooms, history_id)
            cur.execute("UPDATE public.bulk_allot_jobs SET notifications='immediate', updated_at=NOW() WHERE id=%s", (row[0],))
            conn.commit()
            return jsonify(ok=True, released=True)
        except Exception as exc:
            if conn is not None:
                try: conn.rollback()
                except Exception: pass
            return jsonify(ok=False, error=type(exc).__name__), 503
        finally:
            if conn is not None: conn.close()
    target = {"pause": "paused", "resume": "running", "cancel": "cancelled"}.get(action)
    if not target:
        return jsonify(ok=False, error="Invalid action."), 400
    conn = None
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute(
            "UPDATE public.bulk_allot_jobs SET status=%s, "
            "last_error=CASE WHEN %s='paused' THEN 'manual_pause' ELSE last_error END, "
            "updated_at=NOW(), finished_at=CASE WHEN %s='cancelled' THEN NOW() ELSE finished_at END "
            "WHERE status IN ('queued','running','paused') RETURNING id",
            (target, target, target),
        )
        row = cur.fetchone(); conn.commit()
        return jsonify(ok=True, changed=bool(row), status=target)
    except Exception as exc:
        if conn is not None:
            try: conn.rollback()
            except Exception: pass
        return jsonify(ok=False, error=type(exc).__name__), 503
    finally:
        if conn is not None: conn.close()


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
        cur.execute('SELECT "Email", "Payment ID" FROM Registrations')
        email_ids = dict(cur.fetchall())

        cur.execute(
            'SELECT a."Hostel Name", a."Room Number", r."Hostel Type", r."Capacity", r."Password", '
            + ", ".join(f'a."{c}"' for c in MEM_COLS) +
            ' FROM Allocations a JOIN Rooms r '
            'ON r."Hostel Name" = a."Hostel Name" AND r."Room Number" = a."Room Number" '
            'ORDER BY a."Hostel Name", a."Room Number"'
        )
        rooms_by_pid = {}
        for row in sorted(cur.fetchall(), key=room_pair_key):
            members = [m for m in row[5:] if m]
            counts = {}
            for m in members:
                root_pid = parent_map.get(email_ids[m], email_ids[m])
                counts[root_pid] = counts.get(root_pid, 0) + 1
            for pid, beds in counts.items():
                rooms_by_pid.setdefault(pid, []).append({
                    "hostel": row[0],
                    "room": room_id(row[1]),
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
    sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False)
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
            'AND COALESCE(r."Bed", 0) > 0)'
        )
        cap_expr = (
            'CASE WHEN r."Capacity" <= COALESCE(r."Bed", 0) AND r."Capacity" <= 5 '
            'THEN (CASE WHEN r."Capacity" < 0 THEN 0 ELSE r."Capacity" END) '
            'WHEN COALESCE(r."Bed", 0) <= 5 '
            'THEN (CASE WHEN COALESCE(r."Bed", 0) < 0 THEN 0 ELSE COALESCE(r."Bed", 0) END) '
            'ELSE 5 END'
        )
        eff_cap_expr = f'(CASE WHEN {eligible_cond} THEN ({cap_expr}) ELSE 0 END)'
        prio_expr = '(CASE WHEN COALESCE(r."Bed", 0) >= r."Capacity" THEN 1 ELSE 2 END)'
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
            f'COALESCE(SUM(free_beds), 0), '
            f'COALESCE(SUM(CASE WHEN prio = 1 THEN free_beds ELSE 0 END), 0), '
            f'COALESCE(SUM(CASE WHEN prio = 2 THEN free_beds ELSE 0 END), 0) '
            f'FROM (SELECT r."Hostel Type" AS htype, r."Hostel Name" AS hname, ({eff_cap_expr}) AS eff_cap, ({free_expr}) AS free_beds, ({prio_expr}) AS prio '
            f'FROM Rooms r LEFT JOIN Allocations a '
            f'ON a."Hostel Name" = r."Hostel Name" AND a."Room Number" = r."Room Number" '
            f'WHERE r."Hostel Type" IN (\'Boys\', \'Girls\')) sub '
            f'GROUP BY htype, hname'
        )
        grouped = {"Boys": [], "Girls": []}
        for htype, hname, total_rooms, empty_rooms, partial_rooms, full_rooms, rooms_with_free, total_beds, free_beds, p1_free, p2_free in cur.fetchall():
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
                "priority_1_free_beds": int(p1_free or 0),
                "priority_2_free_beds": int(p2_free or 0),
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
        sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False)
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
                    "priority": r.get("priority", 1),
                    "occupants": r.get("occupants", []),
                })
        out.sort(key=lambda x: (x["type"] != "Boys", x["hostel"], room_sort_key(x["room"])))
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
    email = normalize_email(raw_pid)
    body = request.get_json(silent=True) or {}
    assignments = body.get("assignments") or []
    note = body.get("note")
    if note is not None:
        note = str(note).strip()

    if not email:
        return jsonify(ok=False, error="Registered email is required."), 400

    # Fail-closed Room eligibility validation (Bed/Capacity/Cleaning/Lock) before locking, capped at 8s.
    val_res = sheets_sync.validate_rooms_from_sheet(get_conn, max_age=3.0, total_timeout=8.0)
    if not val_res.get("ok", True):
        return jsonify(ok=False, retryable=True, error=val_res.get("error") or "Cannot verify room status with Google Sheets."), 503

    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            g.dr_generation = val_res.get("generation")
            lock_for_allotment(cur)

            booking = find_booking_by_email(cur, email)
            if not booking:
                conn.rollback()
                return jsonify(ok=False, error=f"Registered email '{email}' not found."), 404
            pid = booking["payment_id"]
            if booking["locked"]:
                conn.rollback()
                return jsonify(ok=False, error=f"Booking '{pid}' is merged into {booking['merged_into']['payment_id']}."), 400

            # Normalize and aggregate requested assignments
            req_map = {}
            for item in assignments:
                hostel = str(item.get("hostel") or "").strip()
                try:
                    room_no = room_id(item.get("room"))
                    beds = int(item.get("beds") or 0)
                except (TypeError, ValueError):
                    conn.rollback()
                    return jsonify(ok=False, error="Invalid room or bed count."), 400
                if not hostel or not room_no or beds <= 0:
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
            cur.execute('SELECT "Email" FROM Registrations WHERE "Payment ID" = ANY(%s)', (group_pid_list,))
            group_pid_list = [r[0] for r in cur.fetchall() if r[0]]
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
            _sync_counter_display_on_room_change(cur, pid, booking, given)
            bump_allotments_version(cur)
            if sheets_sync.is_configured():
                sheets_sync.enqueue_outbox_batch(cur, [("allocations", None), ("allotted_rooms", None)])
            conn.commit()

            sheets_sync.wake_outbox_worker(get_conn)
            waiting_list.wake_processor()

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

    return run_endpoint_tx(_tx, f"update_allotment_rooms({email})")


@app.get("/api/settings/fill-order")
def get_fill_order_api():
    conn = None
    try:
        sheets_sync.pull_sheet_to_db(get_conn)
        sheets_sync.discover_new_hostels_from_sheet(get_conn, force=False)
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
            waiting_list.wake_processor()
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
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if ident and ident.get("role") != "admin":
        return jsonify(ok=False, error="Only administrators can reset all allotments."), 403
    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            lock_for_allotment(cur)
            ensure_allotment_logs_table(cur)
            cur.execute("DELETE FROM Allocations")
            cur.execute("DELETE FROM public.allotment_logs")
            waiting_list.ensure_waiting_list_schema(cur)
            cur.execute("DELETE FROM public.waiting_list")
            cur.execute(
                'UPDATE Registrations SET "Merged Into" = NULL '
                'WHERE "Merged Into" IS NOT NULL RETURNING "Payment ID"'
            )
            cleared_merged_pids = [r[0] for r in cur.fetchall()]
            _clear_all_counter_displays(cur)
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
        if dr.enabled():
            return jsonify(ok=False, error="Use the checked synchronization outbox while disaster recovery is enabled."), 409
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
    webhook_generation = None
    if dr.enabled():
        control = dr.status(get_conn)
        if control["mode"] != "NORMAL" or ts_val <= control["changed_at"].timestamp():
            return jsonify(ok=False, error="Webhook belongs to a suspended authority generation."), 409
        webhook_generation = control["generation"]
    timer.mark("auth_parse")

    is_discover = str(body.get("action") or "").strip().lower() == "discover_tabs"
    is_allocation = sheets_sync.is_allocation_tab(body.get("tab"), body.get("headers"))

    def _run_webhook_tx():
        conn = None
        alloc_snapshot = None
        alloc_pre_version = None
        try:
            if is_allocation and not is_discover:
                # Validate inventory and read the complete allocation tab BEFORE
                # taking the DB advisory lock: no lock is held across Sheets I/O.
                val_res = sheets_sync.validate_rooms_from_sheet(
                    get_conn, max_age=3.0, total_timeout=8.0
                )
                timer.mark("alloc_sheet_validation")
                if not val_res.get("ok", True):
                    timer.log(503)
                    return jsonify(
                        ok=False, retryable=True,
                        error=val_res.get("error") or "Cannot verify room inventory with Google Sheets.",
                    ), 503
                alloc_pre_version = sheets_sync._read_allotments_version(get_conn)
                alloc_snapshot = sheets_sync.read_allocations_snapshot(get_conn)
                timer.mark("alloc_snapshot")
                if not alloc_snapshot.get("ok"):
                    timer.log(503)
                    return jsonify(
                        ok=False, retryable=True, error=alloc_snapshot.get("error") or "Cannot read Allocations worksheet."
                    ), 503
            conn = get_conn()
            cur = conn.cursor()
            timer.mark("db_conn")
            g.dr_generation = webhook_generation
            lock_for_allotment(cur)
            timer.mark("lock_wait")
            ensure_phase3_schema(cur)
            ensure_sync_state_table(cur)

            if is_allocation and not is_discover:
                # Optimistic concurrency: the worksheet was read without holding
                # the lock. If allocations changed while reading it, do not apply
                # the stale snapshot; ask Apps Script to resend after a short delay.
                current_version = sheets_sync._get_sync_state(cur, "allotments")
                if alloc_pre_version is not None and current_version != alloc_pre_version:
                    conn.rollback()
                    timer.mark("alloc_version_conflict")
                    timer.log(409)
                    return jsonify(
                        ok=False, retryable=True, deferred=True,
                        error="Allocation state changed while reading the worksheet. Retrying.",
                    ), 409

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

            if is_allocation:
                res = _apply_allocation_transfer_tx(
                    cur, alloc_snapshot or {}, body.get("edited_at_ms"), timer=timer
                )
                timer.mark("apply_rows")
                conn.commit()
                timer.mark("commit")
                if res.get("changed"):
                    sheets_sync.wake_outbox_worker(get_conn)
                    waiting_list.wake_processor()
                timer.log(200)
                payload = {"ok": bool(res.get("ok", True))}
                payload.update({k: v for k, v in res.items() if k != "ok"})
                return jsonify(payload)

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
            if res.get("kind") == "rooms" and res.get("changed", 0) > 0:
                waiting_list.wake_processor()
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


def _no_store_response(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.post("/api/live/<int:counter_id>/login")
def live_display_api_login(counter_id):
    if counter_id not in VALID_COUNTERS:
        return _no_store_response(jsonify(ok=False, error="Counter not found.")), 404
    bucket = f"live_login_{counter_id}"
    if _is_rate_limited(bucket, max_hits=5, window_sec=300, record_hit=False):
        return _no_store_response(jsonify(ok=False, error="Too many failed attempts. Try again in 5 minutes.")), 429
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _no_store_response(jsonify(ok=False, error="A JSON object is required.")), 400
    password = body.get("password", "")
    if not _verify_live_display_password(counter_id, password):
        _is_rate_limited(bucket, max_hits=5, window_sec=300, record_hit=True)
        return _no_store_response(jsonify(ok=False, error="Incorrect display password.")), 401
    return _no_store_response(jsonify(
        ok=True, token=issue_display_token(counter_id), role="display",
        counter_id=counter_id, username=f"display{counter_id}", expires_in=DISPLAY_TOKEN_MAX_AGE,
    ))


def _display_api_identity(counter_id):
    if counter_id not in VALID_COUNTERS:
        return None, 404
    ident = get_display_identity()
    if ident is None:
        return None, 401
    if ident["counter_id"] != counter_id:
        return None, 403
    return ident, 200


@app.get("/api/live/<int:counter_id>/me")
def live_display_api_me(counter_id):
    ident, status = _display_api_identity(counter_id)
    if ident is None:
        return _no_store_response(jsonify(ok=False, error="Unauthorized for this counter display.")), status
    return _no_store_response(jsonify(ok=True, **ident))


@app.post("/api/live/<int:counter_id>/logout")
def live_display_api_logout(counter_id):
    ident, status = _display_api_identity(counter_id)
    if ident is None:
        return _no_store_response(jsonify(ok=False, error="Unauthorized for this counter display.")), status
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        revoke_display_token(auth[7:].strip())
    else:
        session.pop("live_display_counter", None)
    return _no_store_response(jsonify(ok=True))


@app.route("/live/<int:counter_id>/login", methods=["GET", "POST"])
def live_display_login(counter_id):
    if counter_id not in VALID_COUNTERS:
        return ("Counter not found.", 404)
    allowed, _ = _live_display_auth_status(counter_id)
    if allowed:
        return redirect(url_for("live_display_page", counter_id=counter_id))
    error = None
    if request.method == "POST":
        if _is_rate_limited(f"live_login_{counter_id}", max_hits=5, window_sec=300, record_hit=False):
            return _no_store_response(
                app.make_response((render_template("live_login.html", counter_id=counter_id, error="Too many failed attempts. Try again in 5 minutes."), 429))
            )
        pwd = request.form.get("password", "")
        if _verify_live_display_password(counter_id, pwd):
            session["live_display_counter"] = counter_id
            return redirect(url_for("live_display_page", counter_id=counter_id))
        _is_rate_limited(f"live_login_{counter_id}", max_hits=5, window_sec=300, record_hit=True)
        error = f"Incorrect display password for Counter {counter_id}."
    return _no_store_response(
        app.make_response(render_template("live_login.html", counter_id=counter_id, error=error))
    )


@app.route("/live/<int:counter_id>/logout", methods=["GET", "POST"])
def live_display_logout(counter_id):
    if session.get("live_display_counter") == counter_id:
        session.pop("live_display_counter", None)
    return redirect(url_for("live_display_login", counter_id=counter_id))


@app.get("/live/<int:counter_id>")
def live_display_page(counter_id):
    if counter_id not in VALID_COUNTERS:
        return ("Counter not found.", 404)
    allowed, status = _live_display_auth_status(counter_id)
    if not allowed:
        if status == 403:
            return _no_store_response(
                app.make_response((render_template("live_login.html", counter_id=counter_id, error=f"Authorized for a different counter. Sign in to Counter {counter_id}."), 403))
            )
        return redirect(url_for("live_display_login", counter_id=counter_id))
    return _no_store_response(
        app.make_response(render_template("live_display.html", counter_id=counter_id))
    )


@app.get("/api/live/<int:counter_id>/state")
def live_display_state_api(counter_id):
    allowed, status = _live_display_auth_status(counter_id)
    if not allowed:
        return _no_store_response(jsonify(ok=False, error="Unauthorized for this counter display.")), status

    since_raw = request.args.get("since_version")
    since_ver = None
    if since_raw is not None and str(since_raw).strip() != "":
        try:
            since_ver = int(since_raw)
        except (TypeError, ValueError):
            since_ver = None

    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT state, payload_json, version, updated_at "
            "FROM public.counter_displays WHERE counter_id = %s",
            (counter_id,),
        )
        row = cur.fetchone()
        if not row:
            resp = jsonify(ok=True, counter_id=counter_id, state="WAITING", version=1, allotment=None)
            return _no_store_response(resp)

        st, payload_json, ver, upd_at = row
        ver = int(ver or 1)
        expired = False
        if st == "ALLOTTED" and upd_at and LIVE_DISPLAY_MAX_AGE_SEC > 0:
            try:
                upd_dt = upd_at if hasattr(upd_at, "timestamp") else datetime.fromisoformat(str(upd_at).replace("Z", ""))
                if upd_dt.tzinfo is not None:
                    upd_dt = upd_dt.astimezone(timezone.utc).replace(tzinfo=None)
                age_sec = (datetime.now(timezone.utc).replace(tzinfo=None) - upd_dt).total_seconds()
                if age_sec > LIVE_DISPLAY_MAX_AGE_SEC:
                    expired = True
            except Exception:
                pass

        effective_state = "WAITING" if expired else str(st or "WAITING")
        if since_ver is not None and since_ver == ver and not expired:
            resp = jsonify(ok=True, not_modified=True, counter_id=counter_id, version=ver)
            return _no_store_response(resp)

        allotment = None
        if effective_state == "ALLOTTED" and payload_json:
            try:
                allotment = room_payload(json.loads(payload_json))
            except Exception:
                allotment = None
        resp = jsonify(
            ok=True,
            counter_id=counter_id,
            state=effective_state,
            version=ver,
            updated_at=_iso_utc(upd_at),
            allotment=allotment,
        )
        return _no_store_response(resp)
    except Exception as e:
        app.logger.exception("live_display_state_api(%s) failed", counter_id)
        return _no_store_response(jsonify(ok=False, error=f"Server error: {e}")), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _clear_counter_display_tx(target_counter_id, expected_version=None):
    def _tx():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            lock_for_allotment(cur)
            cur.execute("SELECT state, version FROM public.counter_displays WHERE counter_id = %s", (target_counter_id,))
            row = cur.fetchone()
            cur_ver = int(row[1]) if row else 1
            if expected_version is not None and cur_ver != int(expected_version):
                conn.rollback()
                return jsonify(
                    ok=True,
                    cleared=False,
                    reason="stale_version",
                    counter_id=target_counter_id,
                    state=str(row[0]) if row else "WAITING",
                    version=cur_ver,
                )
            cur.execute("INSERT INTO public.allocation_counter_intents(counter_id,request_id) VALUES (%s,NULL) "
                        "ON CONFLICT DO NOTHING", (target_counter_id,))
            cur.execute("SELECT request_id,published_version FROM public.allocation_counter_intents "
                        "WHERE counter_id=%s FOR UPDATE", (target_counter_id,))
            intent_key, published = cur.fetchone()
            if intent_key is not None and published is None:
                conn.rollback()
                return jsonify(ok=True, cleared=False, reason="newer_intent_pending", counter_id=target_counter_id,
                               version=cur_ver)
            cur.execute("UPDATE public.allocation_counter_intents SET request_id=NULL, revision=revision+1, "
                        "published_version=NULL WHERE counter_id=%s", (target_counter_id,))
            cur.execute(
                "UPDATE public.counter_displays "
                "SET state = 'WAITING', payment_id = NULL, payload_json = NULL, "
                "version = COALESCE(version, 1) + 1, updated_at = NOW() "
                "WHERE counter_id = %s RETURNING version",
                (target_counter_id,),
            )
            nrow = cur.fetchone()
            new_ver = int(nrow[0]) if nrow else cur_ver + 1
            conn.commit()
            return jsonify(
                ok=True,
                cleared=True,
                counter_id=target_counter_id,
                state="WAITING",
                version=new_ver,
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

    return run_endpoint_tx(_tx, f"clear_live_display({target_counter_id})")


@app.route("/api/live/clear", methods=["POST", "OPTIONS"])
@app.route("/api/live/<int:counter_id>/clear", methods=["POST", "OPTIONS"])
def live_display_clear_api(counter_id=None):
    if request.method == "OPTIONS":
        return ("", 204)
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if ident is None:
        return jsonify(ok=False, error="Unauthorized."), 401

    body = request.get_json(silent=True) or {}
    req_cid = counter_id if counter_id is not None else body.get("counter_id")
    if ident["role"] == "operator":
        auth_cid = ident.get("counter_id")
        if auth_cid not in VALID_COUNTERS:
            return jsonify(ok=False, error="Operator counter identity missing."), 403
        if req_cid is not None and int(req_cid) != int(auth_cid):
            return jsonify(ok=False, error="Cannot clear another counter's live display."), 403
        target_cid = int(auth_cid)
    else:
        if req_cid is None or int(req_cid) not in VALID_COUNTERS:
            return jsonify(ok=False, error="Valid counter_id (1, 2, or 3) is required."), 400
        target_cid = int(req_cid)

    exp_raw = body.get("expected_version")
    exp_ver = None
    if exp_raw is not None and str(exp_raw).strip() != "":
        try:
            exp_ver = int(exp_raw)
        except (TypeError, ValueError):
            exp_ver = None
    if exp_ver is None:
        return jsonify(ok=True, cleared=False, reason="expected_version_required", counter_id=target_cid)
    return _clear_counter_display_tx(target_cid, expected_version=exp_ver)


def _dr_db_image(cur):
    cur.execute('SELECT "Hostel Name","Room Number","Mem 1","Mem 2","Mem 3","Mem 4","Mem 5" FROM Allocations')
    return dr.allocation_image(sheets_sync._normalized_allocation_map(cur.fetchall()))


@app.route("/api/disaster-recovery", methods=["GET","POST"])
def disaster_recovery_admin():
    if not dr.enabled():
        return jsonify(enabled=False), 404
    if get_auth_identity()["role"] != "admin":
        return jsonify(error="Administrator access required."), 403
    body = request.get_json(silent=True) or {}
    with dr.transaction(get_conn) as cur:
        if request.method == "POST":
            if not request.is_json or body.get("confirm") is not True:
                return jsonify(error="Explicit confirmation required."), 400
            dr.fence_writers(cur)
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
            s = dr.state(cur,"FOR UPDATE")
            if body.get("generation") != s["generation"]:
                return jsonify(error="Authority changed. Refresh and review."), 409
            action = body.get("action")
            if action == "database_only" and s["mode"] == "NORMAL" and s["fresh"] and not s["blocked"]:
                dr.transition(cur,"DATABASE_ONLY","Administrator requested database-only operation")
            elif action == "manual" and s["mode"] in ("NORMAL","DATABASE_ONLY") and s["fresh"]:
                generation = dr.transition(cur,"MANUAL_SHEETS","Database fenced. Verify rooms before manual use.","manual")
                cur.execute("INSERT INTO public.dr_manual_sessions(generation,base,census) VALUES (%s,%s::jsonb,public.dr_census())",
                            (generation,json.dumps(_dr_db_image(cur))))
            elif action == "pause" and s["mode"] != "MANUAL_SHEETS":
                dr.transition(cur,"RECOVERING","Administrator paused allotments","paused")
            elif action == "retry" and s["mode"] == "RECOVERING":
                dr.transition(cur,"RECOVERING","Administrator requested verification")
                cur.execute("UPDATE public.dr_control SET blocked=false,next_probe=NULL WHERE singleton")
            else:
                return jsonify(error="Transition requires current authority and verified inventory."), 409
        control = dr.state(cur)
        cur.execute("SELECT status,count(*) FROM public.sheet_sync_outbox GROUP BY status")
        counts = dict(cur.fetchall())
        cur.execute("SELECT generation,mode,reason,changed_at FROM public.dr_history ORDER BY generation DESC LIMIT 15")
        history = cur.fetchall()
        cur.execute("SELECT generation,kind,recorded_at FROM public.dr_conflicts ORDER BY recorded_at DESC LIMIT 30")
        conflicts = cur.fetchall()
        if request.args.get("conflict") and request.args.get("generation",type=int):
            cur.execute("SELECT baseline,observed,desired FROM public.dr_conflicts WHERE generation=%s AND kind=%s",
                        (request.args.get("generation",type=int), request.args["conflict"]))
            return jsonify(conflict=cur.fetchone())
        return jsonify(enabled=True,control=control,outbox=counts,history=history,conflicts=conflicts,
                       render="reachable",supabase="reachable",automatic=control["mode"]=="NORMAL" or
                       (control["mode"]=="DATABASE_ONLY" and control["fresh"]),outgoing=control["mode"]=="NORMAL",
                       manual=control["mode"]=="MANUAL_SHEETS")


@app.post("/api/disaster-recovery/resolve")
def resolve_recovery_conflict():
    if not dr.enabled() or get_auth_identity()["role"] != "admin":
        return jsonify(error="Administrator required."),403
    body = request.get_json(silent=True) or {}
    prefer = body.get("prefer")
    if body.get("confirm") is not True or prefer not in ("database","worksheet"):
        return jsonify(error="Select and confirm a resolution."),400
    # Fetch all external state before taking the allocation lock.
    ss = sheets_sync._get_spreadsheet()
    rooms, observed = recovery_worker._snapshot(ss)
    with dr.transaction(get_conn) as cur:
        dr.fence_writers(cur)
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
        s = dr.state(cur,"FOR UPDATE")
        if s["mode"] != "RECOVERING" or s["checkpoint"] != "conflict" or s["generation"] != body.get("generation"):
            return jsonify(error="Conflict generation changed."),409
        cur.execute("SELECT baseline,observed,desired FROM dr_conflicts WHERE generation=%s AND kind='allocations'",
                    (s["generation"],))
        versions = cur.fetchone()
        current = _dr_db_image(cur)
        if not versions or versions[1:] != (observed,current) or dr.rooms_digest(rooms) != dr.baseline(cur,"rooms"):
            return jsonify(error="Room inventory or an allocation version changed. Retry verification."),409
        if versions[0] is None:
            return jsonify(error="Missing common allocation baseline."),409
        try:
            merged = dr.merge_allocations(versions[0],current,observed,set(),prefer=prefer)
        except ValueError as exc:
            return jsonify(error=str(exc)),409
        cur.execute("SELECT set_config('hospi.dr_import',%s,true)",(str(s["generation"]),))
        result = _apply_allocation_transfer_tx(cur,{"records":[dict(zip(sheets_sync.ALLOC_HEADERS,r)) for r in merged]},None)
        if not result["ok"]:
            return jsonify(error="Merged result fails eligibility checks.",details=result),409
        dr.save(cur,"allocations",observed)
        sheets_sync.enqueue_outbox_batch(cur,[("allocations",None),("allotted_rooms",None)])
        dr.transition(cur,"RECOVERING","Administrator reconciled conflicting participants using "+prefer,"probe")
        return jsonify(ok=True)


@app.post("/api/webhooks/recovery-monitor")
def recovery_monitor():
    secret = os.getenv("SHEETS_WEBHOOK_SECRET","")
    if not dr.enabled() or not secret or not hmac.compare_digest(
        request.headers.get("Authorization",""), "Bearer " + secret
    ):
        return jsonify(ok=False), 403
    body = request.get_json(silent=True) or {}
    with dr.transaction(get_conn) as cur:
        s = dr.state(cur)
        if s["mode"] != "MANUAL_SHEETS":
            return jsonify(ok=True,mode=s["mode"],generation=s["generation"])
        generation = s["generation"]
        cur.execute("SELECT base,census FROM public.dr_manual_sessions WHERE generation=%s",(generation,))
        base, census = cur.fetchone()
        if body.get("action") != "sealed":
            return jsonify(ok=True,mode=s["mode"],generation=generation,base=base,census=census)
        if body.get("generation") != generation or not isinstance(body.get("rows"),list):
            return jsonify(error="Stale or incomplete manual checkpoint."), 409
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
        s = dr.state(cur,"FOR UPDATE")
        if s["generation"] != generation or _dr_db_image(cur) != dr.normalize_allocation_image(base):
            return jsonify(error="Manual authority no longer matches database."), 409
        # Keep the sealed input even if validation rejects it.
        rows = body["rows"]
        cur.execute("UPDATE public.dr_manual_sessions SET sealed=%s::jsonb,journal=%s::jsonb WHERE generation=%s",
                    (json.dumps(rows),json.dumps(body.get("journal")),generation))
        cur.execute("SAVEPOINT manual_import")
        cur.execute("SELECT set_config('hospi.dr_import',%s,true)",(str(generation),))
        result = _apply_allocation_transfer_tx(cur,{"records":rows},None)
        if not result["ok"]:
            cur.execute("ROLLBACK TO SAVEPOINT manual_import")
            dr.conflict(cur,generation,"manual",base,rows,result["errors"])
            return jsonify(error="Manual edits require review.",errors=result["errors"]),409
        dr.transition(cur,"RECOVERING","Manual journal imported","probe")
        cur.execute("UPDATE public.dr_control SET blocked=false,next_probe=NULL WHERE singleton")
        return jsonify(ok=True,mode="RECOVERING",generation=generation+1)


@app.get("/api/waiting-list")
def list_waiting_list_api():
    """Return active waiting-list summary and FIFO entries with current room progress."""
    include_completed = request.args.get("include_completed", "0").strip().lower() in ("1", "true", "yes")
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        summary = waiting_list.active_waiting_summary(cur)
        entries = waiting_list.list_waiting_entries(cur, include_completed=include_completed, rooms_fn=rooms_of)
        return jsonify(ok=True, summary=summary, entries=entries)
    except Exception as exc:
        app.logger.exception("list_waiting_list_api failed")
        return jsonify(ok=False, error=f"Server error: {exc}"), 500
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@app.post("/api/waiting-list/process")
def process_waiting_list_api():
    """Admin-only manual trigger to run an immediate waiting-list clearance pass."""
    ident = getattr(g, "auth_identity", None) or get_auth_identity()
    if ident and ident.get("role") != "admin":
        return jsonify(ok=False, error="Only administrators can manually trigger waiting-list processing."), 403
    res = waiting_list.process_waiting_list(trigger="manual")
    return jsonify(**res), (200 if res.get("ok") else 500)


# Outside request handling. Dedicated deployments disable the embedded poller.
waiting_list.register_runtime_hooks(
    get_conn=get_conn,
    lock_fn=lock_for_allotment,
    find_booking_fn=find_booking,
    load_rooms_fn=load_rooms,
    rooms_of_fn=rooms_of,
    write_group_plan_fn=write_group_plan,
    upsert_log_fn=upsert_allotment_log,
    bump_version_fn=bump_allotments_version,
    enqueue_email_fn=allocation_emails.enqueue_safely,
    sheets_sync_mod=sheets_sync,
    sync_display_fn=_sync_waiting_counter_display,
    resume_bulk_fn=lambda: bulk_allot.start(get_conn, _bulk_allocate_one),
)
waiting_list.start_waiting_worker()
recovery_worker.start(get_conn)
allocation_emails.start_embedded_worker()
allocation_whatsapp.start_embedded_worker()
if os.environ.get("BULK_ALLOT_ENABLED", "false").strip().lower() in ("1", "true", "yes"):
    try:
        bulk_allot.start(get_conn, _bulk_allocate_one)
    except Exception:
        app.logger.exception("Bulk allot worker startup failed")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    ssl = "adhoc" if os.environ.get("LOCAL_HTTPS") == "1" else None
    app.run(host="0.0.0.0", port=port, ssl_context=ssl, threaded=True)
