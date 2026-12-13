"""
Two-way sync between PostgreSQL and Google Sheets.

Required environment variables (sync is a no-op if not set):
  GOOGLE_SHEET_ID            The spreadsheet ID from the Google Sheets URL
  GOOGLE_SERVICE_ACCOUNT_JSON  Full JSON string of the Google Service Account key
                               (or set GOOGLE_SERVICE_ACCOUNT_FILE to a local .json path)
"""

import json
import re
import logging
import os
import secrets
import random
import disaster_recovery as dr
from registrations_csv import registration_key_for_email, registration_keys_for_emails
import threading
import time
from datetime import datetime, timedelta, timezone

import gspread
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

REG_HEADERS = [
    "Name", "Email", "Team Name", "Phone",
    "Total Males", "Total Females", "Ticket Type", "Amount",
    "Status", "Registered At", "QR Generated", "Merged Into",
]


def registrations_from_csv(cur):
    """CSV uploads make PostgreSQL authoritative for registration rows."""
    cur.execute("SELECT value FROM public.app_settings WHERE key = 'registrations_source'")
    row = cur.fetchone()
    return bool(row and str(row[0]).strip().lower() == "csv")
ROOM_HEADERS = [
    "Hostel Name", "Room Number", "Hostel Type", "Capacity",
    "Bed", "Lock Put", "Password", "Cleaning",
]
ALLOC_HEADERS = [
    "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5",
    "Confirm Delete", "Sync Status",
]
ALLOC_TAB = os.environ.get("ALLOC_SHEET_TAB", "Allotments").strip() or "Allotments"
# Alternate worksheet names accepted for incoming edits. The configured ALLOC_TAB
# remains the canonical write target unless it does not exist in the spreadsheet.
ALLOC_TAB_ALIASES = ["Allocations", "Allotments"]
ALLOTTED_TAB = os.environ.get("ALLOTTED_SHEET_TAB", "Allotted Rooms").strip() or "Allotted Rooms"

ALLOTTED_HEADERS = [
    "Registered Email", "Group Name", "Leader Name", "Email",
    "Total Males", "Total Females", "Total People",
    "Merged Members", "Allotted Rooms", "Room Passwords",
    "Note", "Allotted At", "Updated At",
]

# Prevent overlapping background pushes/pulls to the same sheet.
_sheet_lock = threading.Lock()
_pull_lock = threading.Lock()
_pull_spawn_lock = threading.Lock()
_pull_in_flight = False
_last_pull_ts = 0.0
PULL_INTERVAL_SEC = float(os.environ.get("SHEET_SYNC_INTERVAL", "8"))
STATS_SYNC_INTERVAL_SEC = float(os.environ.get("STATS_SYNC_INTERVAL", "45"))

# Pushes run in background threads. A forced pull (right before allotting) waits
# for them: reading the sheet while a push is still in flight would pull the
# pre-push rooms back into the DB and hand out a bed that is already taken.
_push_cond = threading.Condition()
_pending_pushes = 0

# Durable retry queue for failed Google Sheets writes (persisted in DB when reachable).
_retry_lock = threading.Lock()
_retry_queue = []  # list of dicts: {"kind": str, "payload": any, "attempts": int, "last_error": str}
_retry_worker_running = False
_outbox_table_ensured = False
_outbox_worker_lock = threading.Lock()
_outbox_worker_running = False
_outbox_wakeup = threading.Event()
_WORKER_ID = f"w_{os.getpid()}_{secrets.token_hex(3)}"


def _is_postgres_conn(conn):
    return hasattr(conn, "_conn") or "psycopg" in type(conn).__module__


def ensure_outbox_table(cur):
    """Schema managed via migrate_outbox_and_sync_state.sql; no runtime DDL."""
    global _outbox_table_ensured
    _outbox_table_ensured = True


class StaleOutboxClaimError(RuntimeError):
    """Raised when an outbox worker's claim was superseded before writing to Sheets."""


class IncomingAllocationEditPending(RuntimeError):
    """The worksheet changed since the last committed push; do not overwrite it."""


def _bump_sync_state(cur, key):
    _bump_sync_states(cur, key)


def _bump_sync_states(cur, *keys):
    clean = [str(k).strip() for k in keys if str(k).strip()]
    if not clean:
        return
    try:
        ph = ", ".join(["%s"] * len(clean))
        cur.execute(
            f"UPDATE public.sync_state SET version = version + 1, updated_at = NOW() WHERE key IN ({ph})",
            tuple(clean),
        )
    except Exception:
        pass


def _get_sync_state(cur, key):
    try:
        cur.execute("SELECT version FROM public.sync_state WHERE key = %s", (key,))
        row = cur.fetchone()
        return int(row[0]) if row else 1
    except Exception:
        return 1


def _verify_active_claim(get_conn, claim_ctx):
    if not claim_ctx or get_conn is None:
        return True
    job_id, claim_token = claim_ctx
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM public.sheet_sync_outbox "
            "WHERE id = %s AND claim_token = %s AND status = 'processing'",
            (job_id, claim_token),
        )
        return cur.fetchone() is not None
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def enqueue_outbox(cur, kind, payload=None):
    """Insert or coalesce a durable outbox job inside the caller's DB transaction."""
    return enqueue_outbox_batch(cur, [(kind, payload)])


def enqueue_outbox_batch(cur, jobs):
    """Insert or coalesce multiple durable outbox jobs in minimal round trips inside caller's tx."""
    clean_jobs = [(str(k).strip(), p) for k, p in (jobs or []) if str(k).strip()]
    if not clean_jobs:
        return None
    ensure_outbox_table(cur)
    _bump_sync_state(cur, "outbox_seq")
    job_keys = list(dict.fromkeys(k for k, _ in clean_jobs))
    ph = ", ".join(["%s"] * len(job_keys))
    cur.execute(
        f"SELECT id, job_key, status, payload FROM public.sheet_sync_outbox "
        f"WHERE job_key IN ({ph}) AND status IN ('pending', 'failed') "
        "ORDER BY id DESC" + (" FOR UPDATE" if dr.enabled() else ""),
        tuple(job_keys),
    )
    existing_by_key = {}
    for ex_id, jk, _, ex_payload in cur.fetchall():
        if jk not in existing_by_key:
            existing_by_key[jk] = (ex_id, ex_payload)

    last_id = None
    reg_updates = []
    simple_update_ids = []
    inserts = []
    for kind, payload in clean_jobs:
        ex = existing_by_key.get(kind)
        if ex:
            ex_id, ex_payload = ex
            last_id = ex_id
            if kind == "registrations" and payload:
                prev_list = json.loads(ex_payload) if ex_payload else []
                merged = list(dict.fromkeys((prev_list or []) + list(payload)))
                merged_json = json.dumps(merged)
                existing_by_key[kind] = (ex_id, merged_json)
                reg_updates.append((merged_json, ex_id))
            else:
                simple_update_ids.append(ex_id)
        else:
            p_json = json.dumps(payload) if payload is not None else None
            inserts.append((kind, kind, p_json))

    if reg_updates:
        cur.executemany(
            "UPDATE public.sheet_sync_outbox "
            "SET payload = %s, status = 'pending', next_run_at = NOW(), updated_at = NOW() "
            "WHERE id = %s",
            reg_updates,
        )
    if simple_update_ids:
        uniq_ids = list(dict.fromkeys(simple_update_ids))
        id_ph = ", ".join(["%s"] * len(uniq_ids))
        cur.execute(
            f"UPDATE public.sheet_sync_outbox "
            f"SET status = 'pending', next_run_at = NOW(), updated_at = NOW() "
            f"WHERE id IN ({id_ph})",
            tuple(uniq_ids),
        )
    if inserts:
        cur.executemany(
            "INSERT INTO public.sheet_sync_outbox (job_key, kind, payload, status) "
            "VALUES (%s, %s, %s, 'pending')",
            inserts,
        )
    return last_id


def _is_deadlock_error(exc):
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate in ("40P01", "40001"):
        return True
    cls_name = type(exc).__name__
    return cls_name in ("DeadlockDetected", "SerializationFailure") or "deadlock detected" in str(exc).lower()


def _run_sync_deadlock_retry(fn, max_attempts=3):
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            if not _is_deadlock_error(exc) or attempt + 1 >= max_attempts:
                raise
            log.warning("Transient deadlock in sheets_sync (attempt %s/%s); retrying", attempt + 1, max_attempts)
            time.sleep(0.02 + (attempt * 0.03))


def _claim_next_outbox_job(get_conn, ignore_backoff=False):
    def _once():
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            ensure_outbox_table(cur)
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            stale_cutoff = (now_utc - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
            now_str = now_utc.strftime("%Y-%m-%d %H:%M:%S")
            skip_locked = " FOR UPDATE SKIP LOCKED" if _is_postgres_conn(conn) else ""
            failed_cond = "status = 'failed'" if ignore_backoff else "status = 'failed' AND next_run_at <= %s"
            params = (stale_cutoff,) if ignore_backoff else (now_str, stale_cutoff)
            cur.execute(
                "SELECT id, kind, payload, attempts FROM public.sheet_sync_outbox "
                f"WHERE (status = 'pending' OR ({failed_cond}) OR (status = 'processing' AND locked_at <= %s)) "
                f"ORDER BY id ASC LIMIT 1{skip_locked}",
                params,
            )
            row = cur.fetchone()
            if not row:
                conn.commit()
                return None
            job_id, kind, raw_payload, attempts = row
            generation = dr.state(cur)["generation"] if dr.enabled() else None
            claim_token = secrets.token_hex(8)
            cur.execute(
                "UPDATE public.sheet_sync_outbox "
                "SET status = 'processing', locked_at = %s, worker_id = %s, claim_token = %s, updated_at = %s "
                "WHERE id = %s",
                (now_str, _WORKER_ID, claim_token, now_str, job_id),
            )
            conn.commit()
            return {
                "id": job_id, "generation": generation,
                "kind": kind,
                "payload": json.loads(raw_payload) if raw_payload else None,
                "attempts": int(attempts or 0),
                "claim_token": claim_token,
            }
        except Exception as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if _is_deadlock_error(exc):
                raise
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    try:
        return _run_sync_deadlock_retry(_once)
    except Exception:
        return None


def _complete_outbox_job(get_conn, job_id, claim_token):
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM public.sheet_sync_outbox WHERE id = %s AND claim_token = %s",
            (job_id, claim_token),
        )
        if cur.rowcount > 0:
            _bump_sync_state(cur, "outbox_seq")
        conn.commit()
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _fail_outbox_job(get_conn, job_id, claim_token, attempts, err_msg):
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        next_attempts = int(attempts or 0) + 1
        delay = min(30, 2 ** min(next_attempts, 5))
        if dr.enabled():
            delay *= random.uniform(.8,1.2)
        next_run = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=delay)).strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            "UPDATE public.sheet_sync_outbox "
            "SET status = 'failed', attempts = %s, next_run_at = %s, last_error = %s, updated_at = NOW() "
            "WHERE id = %s AND claim_token = %s",
            (next_attempts, next_run, str(err_msg)[:500], job_id, claim_token),
        )
        conn.commit()
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _defer_outbox_job(get_conn, job_id, claim_token, err_msg, delay_sec=1):
    """Return a job to pending without counting an attempt (incoming edit wins)."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        next_run = (
            datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=delay_sec)
        ).strftime("%Y-%m-%d %H:%M:%S")
        cur.execute(
            "UPDATE public.sheet_sync_outbox "
            "SET status = 'pending', next_run_at = %s, locked_at = NULL, worker_id = NULL, "
            "claim_token = NULL, last_error = %s, updated_at = NOW() "
            "WHERE id = %s AND claim_token = %s",
            (next_run, str(err_msg)[:500], job_id, claim_token),
        )
        conn.commit()
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _run_outbox_job(get_conn, job):
    kind = job["kind"]
    claim_ctx = (job["id"], job["claim_token"]) if job.get("id") and job.get("claim_token") else None
    if kind == "allocations":
        _push_allocations_sync(get_conn, claim_ctx=claim_ctx)
    elif kind == "allotted_rooms":
        _push_allotted_sync(get_conn, claim_ctx=claim_ctx)
    elif kind == "registrations":
        _push_registrations_sync(get_conn, job.get("payload") or [], claim_ctx=claim_ctx)
    else:
        raise ValueError("Unknown Sheets outbox operation: " + kind)


def wake_outbox_worker(get_conn):
    """Start the outbox worker if needed and wake it immediately."""
    global _outbox_worker_running
    if not is_configured():
        return
    with _outbox_worker_lock:
        if _outbox_worker_running:
            _outbox_wakeup.set()
            return
        _outbox_worker_running = True

    def _worker():
        global _outbox_worker_running
        try:
            while True:
                _outbox_wakeup.clear()
                if not is_configured():
                    return
                if dr.enabled() and dr.status(get_conn)["mode"] != "NORMAL":
                    return
                processed_any = False
                while True:
                    job = _claim_next_outbox_job(get_conn)
                    if not job:
                        break
                    processed_any = True
                    try:
                        _begin_push()
                        try:
                            _run_outbox_job(get_conn, job)
                        finally:
                            _end_push()
                        _complete_outbox_job(get_conn, job["id"], job["claim_token"])
                    except StaleOutboxClaimError:
                        log.warning("Aborted stale outbox claim %s (%s) before Sheet write", job["id"], job["kind"])
                        break
                    except IncomingAllocationEditPending as exc:
                        log.info("Deferred outbox job %s (%s): %s", job["id"], job["kind"], exc)
                        _defer_outbox_job(get_conn, job["id"], job["claim_token"], exc, delay_sec=1)
                        break
                    except Exception as exc:
                        log.exception("Outbox job %s (%s) failed; scheduling retry", job["id"], job["kind"])
                        if dr.enabled():
                            dr.failed(get_conn, exc, job["generation"])
                        _fail_outbox_job(get_conn, job["id"], job["claim_token"], job["attempts"], exc)
                        break
                if not processed_any:
                    _outbox_wakeup.wait(2.0)
                    if not _outbox_wakeup.is_set():
                        if not _claim_check_pending(get_conn):
                            return
                else:
                    _outbox_wakeup.wait(0.1)
        finally:
            with _outbox_worker_lock:
                _outbox_worker_running = False

    threading.Thread(target=_worker, daemon=True).start()


def _claim_check_pending(get_conn):
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        ensure_outbox_table(cur)
        cur.execute("SELECT 1 FROM public.sheet_sync_outbox LIMIT 1")
        return cur.fetchone() is not None
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _record_failed_push(kind, payload, err, get_conn=None):
    with _retry_lock:
        # Coalesce duplicate pending jobs of the same kind
        if kind == "allotted_rooms":
            if any(j["kind"] == "allotted_rooms" for j in _retry_queue):
                return
        elif kind == "allocations":
            if any(j["kind"] == "allocations" for j in _retry_queue):
                return
        elif kind == "registrations":
            for j in _retry_queue:
                if j["kind"] == "registrations":
                    j["payload"] = list(dict.fromkeys((j["payload"] or []) + (payload or [])))
                    return
        _retry_queue.append({
            "kind": kind,
            "payload": payload,
            "attempts": 1,
            "last_error": str(err),
            "created_at": time.time(),
        })
    if get_conn is not None:
        _persist_retry_job(get_conn, kind, payload, str(err))
    if get_conn is not None:
        _start_retry_worker(get_conn)


def _persist_retry_job(get_conn, kind, payload, err_msg):
    """Enqueue failed sync job into durable public.sheet_sync_outbox without runtime DDL."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        enqueue_outbox(cur, kind, payload=payload, job_key=kind)
        conn.commit()
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _clear_persisted_retries(get_conn):
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("DELETE FROM sheet_sync_queue")
        conn.commit()
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


_retries_loaded = False
_retries_load_lock = threading.Lock()


def load_persisted_retries(get_conn):
    """Reload pending outbox jobs from Supabase after a server/worker restart."""
    global _retries_loaded
    if _retries_loaded or not is_configured():
        return 0
    with _retries_load_lock:
        if _retries_loaded:
            return 0
        _retries_loaded = True
    conn = None
    loaded = 0
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT kind, payload, attempts, last_error FROM sheet_sync_queue ORDER BY id ASC"
        )
        rows = cur.fetchall()
        for kind, raw_payload, attempts, last_error in rows:
            payload = json.loads(raw_payload) if raw_payload else None
            with _retry_lock:
                if kind in ("allocations", "allotted_rooms") and any(j["kind"] == kind for j in _retry_queue):
                    continue
                _retry_queue.append({
                    "kind": kind,
                    "payload": payload,
                    "attempts": int(attempts or 1),
                    "last_error": str(last_error or ""),
                    "created_at": time.time(),
                })
                loaded += 1
        if loaded:
            _start_retry_worker(get_conn)
        return loaded
    except Exception:
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _acquire_dist_sheet_lock(get_conn, try_only=False):
    """Cross-worker PostgreSQL advisory lock for Google Sheets sync (falls back cleanly on SQLite)."""
    if get_conn is None:
        return None
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        if try_only:
            cur.execute("SELECT pg_try_advisory_lock(hashtext('hospi_sheets_sync'))")
            row = cur.fetchone()
            if not row or not row[0]:
                conn.close()
                return False
        else:
            cur.execute("SELECT pg_advisory_lock(hashtext('hospi_sheets_sync'))")
        return conn
    except Exception:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return None


def _release_dist_sheet_lock(lock_conn):
    if not lock_conn:
        return
    try:
        cur = lock_conn.cursor()
        cur.execute("SELECT pg_advisory_unlock(hashtext('hospi_sheets_sync'))")
        lock_conn.commit()
    except Exception:
        pass
    finally:
        try:
            lock_conn.close()
        except Exception:
            pass


_retry_wakeup = threading.Event()
_ss_cache_lock = threading.Lock()
_cached_ss = None
_cached_ss_key = None
_cached_ss_ts = 0.0
_last_full_color_sig = None


def _start_retry_worker(get_conn):
    global _retry_worker_running
    with _retry_lock:
        if _retry_worker_running:
            _retry_wakeup.set()
            return
        _retry_worker_running = True

    def _worker():
        global _retry_worker_running
        backoff = 2.0
        try:
            while True:
                _retry_wakeup.wait(backoff)
                _retry_wakeup.clear()
                if not is_configured():
                    return
                with _retry_lock:
                    if not _retry_queue:
                        return
                    job = _retry_queue[0]
                try:
                    if job["kind"] == "allocations":
                        _push_allocations_sync(get_conn)
                    elif job["kind"] == "allotted_rooms":
                        _push_allotted_sync(get_conn)
                    elif job["kind"] == "registrations":
                        _push_registrations_sync(get_conn, job["payload"])
                    with _retry_lock:
                        if _retry_queue and _retry_queue[0] is job:
                            _retry_queue.pop(0)
                        empty = len(_retry_queue) == 0
                    if empty:
                        _clear_persisted_retries(get_conn)
                        return
                    backoff = 2.0
                except Exception as exc:
                    job["attempts"] += 1
                    job["last_error"] = str(exc)
                    backoff = min(30.0, backoff * 2.0)
        finally:
            with _retry_lock:
                _retry_worker_running = False

    threading.Thread(target=_worker, daemon=True).start()


def get_retry_status(get_conn=None):
    jobs = []
    with _retry_lock:
        jobs.extend(
            {"kind": j["kind"], "attempts": j["attempts"], "last_error": j["last_error"]}
            for j in _retry_queue
        )
    if get_conn is not None:
        conn = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            ensure_outbox_table(cur)
            cur.execute("SELECT kind, attempts, last_error FROM public.sheet_sync_outbox ORDER BY id ASC")
            for kind, attempts, last_error in cur.fetchall():
                jobs.append({"kind": kind, "attempts": int(attempts or 0), "last_error": last_error or ""})
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return {"pending": len(jobs), "jobs": jobs}


def flush_retries(get_conn):
    """Synchronously replay any queued failed Google Sheets writes and pending outbox jobs."""
    replayed = 0
    while True:
        with _retry_lock:
            if not _retry_queue:
                break
            job = _retry_queue[0]
        if job["kind"] == "allocations":
            _push_allocations_sync(get_conn)
        elif job["kind"] == "allotted_rooms":
            _push_allotted_sync(get_conn)
        elif job["kind"] == "registrations":
            _push_registrations_sync(get_conn, job["payload"])
        with _retry_lock:
            if _retry_queue and _retry_queue[0] is job:
                _retry_queue.pop(0)
        replayed += 1
    if replayed:
        _clear_persisted_retries(get_conn)
    while True:
        job = _claim_next_outbox_job(get_conn, ignore_backoff=True)
        if not job:
            break
        try:
            _run_outbox_job(get_conn, job)
            _complete_outbox_job(get_conn, job["id"], job["claim_token"])
            replayed += 1
        except IncomingAllocationEditPending as exc:
            _defer_outbox_job(get_conn, job["id"], job["claim_token"], exc, delay_sec=1)
        except Exception as exc:
            _fail_outbox_job(get_conn, job["id"], job["claim_token"], job["attempts"], exc)
            raise
    return replayed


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


def _invalidate_spreadsheet_cache():
    global _cached_ss, _cached_ss_key, _cached_ss_ts
    with _ss_cache_lock:
        _cached_ss = None
        _cached_ss_key = None
        _cached_ss_ts = 0.0


def _get_spreadsheet():
    global _cached_ss, _cached_ss_key, _cached_ss_ts
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    raw_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    json_file = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    if not raw_json and not json_file:
        raise RuntimeError("Google Service Account credentials not configured.")
    cache_key = (sheet_id, raw_json or json_file)
    now = time.monotonic()
    with _ss_cache_lock:
        if _cached_ss is not None and _cached_ss_key == cache_key and (now - _cached_ss_ts) < 600.0:
            return _cached_ss
    if raw_json:
        info = json.loads(raw_json)
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    else:
        creds = Credentials.from_service_account_file(json_file, scopes=SCOPES)
    client = gspread.authorize(creds)
    if dr.enabled():
        client.set_timeout((2, 5))
    ss = client.open_by_key(sheet_id)
    with _ss_cache_lock:
        _cached_ss = ss
        _cached_ss_key = cache_key
        _cached_ss_ts = time.monotonic()
    return ss


_ws_cache_lock = threading.Lock()
_ws_cache = {}
_alloc_title_cache = {}


def _get_cached_ws(ss, title):
    ss_key = getattr(ss, "id", id(ss))
    ckey = (ss_key, str(title).strip())
    now = time.monotonic()
    with _ws_cache_lock:
        cached = _ws_cache.get(ckey)
        if cached and cached[0] is ss and (now - cached[2]) < 60.0:
            return cached[1]
    return None


def _set_cached_ws(ss, title, ws):
    if ss is None or ws is None:
        return
    t_clean = str(title or "").strip()
    if not t_clean:
        return
    ss_key = getattr(ss, "id", id(ss))
    with _ws_cache_lock:
        _ws_cache[(ss_key, t_clean)] = (ss, ws, time.monotonic())


def _invalidate_ws_cache(ss=None, title=None):
    with _ws_cache_lock:
        if ss is None and title is None:
            _ws_cache.clear()
            _alloc_title_cache.clear()
            return
        ss_key = getattr(ss, "id", id(ss)) if ss is not None else None
        t_clean = str(title).strip() if title is not None else None
        for k in list(_ws_cache.keys()):
            if (ss_key is None or k[0] == ss_key) and (t_clean is None or k[1] == t_clean):
                _ws_cache.pop(k, None)
        if t_clean is None:
            for ak in list(_alloc_title_cache.keys()):
                if ss_key is None or ak == ss_key:
                    _alloc_title_cache.pop(ak, None)
        else:
            alloc_names = {n.lower() for n in allocation_tab_names()}
            for ak in list(_alloc_title_cache.keys()):
                if ss_key is not None and ak != ss_key:
                    continue
                entry = _alloc_title_cache.get(ak)
                if t_clean.lower() in alloc_names or (entry and entry[1] == t_clean):
                    _alloc_title_cache.pop(ak, None)


def _get_or_create_tab(ss, title, headers):
    ws = _get_cached_ws(ss, title)
    if ws is not None:
        return ws
    try:
        ws = ss.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = ss.add_worksheet(title=title, rows=1200, cols=len(headers))
        ws.update("A1", [headers])
        if is_allocation_tab(title):
            ss_key = getattr(ss, "id", id(ss))
            with _ws_cache_lock:
                _alloc_title_cache[ss_key] = (ss, str(title).strip(), time.monotonic())
    _set_cached_ws(ss, title, ws)
    return ws


def _rows_to_records(values):
    """Convert raw 2D sheet values into a list of dicts keyed by stripped header."""
    if not values or len(values) < 2:
        return []
    headers = [str(h).strip() for h in values[0]]
    if "Name" in headers and "Total Males" in headers and "Email" not in headers:
        raise ValueError("Registrations require an Email column")
    records = []
    for row in values[1:]:
        if not any(str(c).strip() for c in row):
            continue
        rec = {}
        for i, h in enumerate(headers):
            if h:
                rec[h] = row[i] if i < len(row) else ""
        for field in ("Email", "Merged Into", *[f"Mem {n}" for n in range(1, 6)]):
            if field in rec:
                rec[field] = str(rec[field] or "").strip().lower()
        records.append(rec)
    if "Email" in headers and "Name" in headers:
        seen = set()
        for rec in records:
            email = rec.get("Email", "")
            if not email:
                continue  # Existing unallocated rows may have no registered email.
            if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 150:
                raise ValueError("Every registration requires a valid registered Email")
            if email in seen:
                raise ValueError("Duplicate registered email: " + email)
            seen.add(email)
    return records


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


_room_tabs_cache_lock = threading.Lock()
_room_tabs_cache_ss = None
_room_tabs_cache_key = None
_room_tabs_cache_titles = None
_room_tabs_cache_ts = 0.0


def _invalidate_room_tabs_cache():
    global _room_tabs_cache_ss, _room_tabs_cache_key, _room_tabs_cache_titles, _room_tabs_cache_ts
    with _room_tabs_cache_lock:
        _room_tabs_cache_ss = None
        _room_tabs_cache_key = None
        _room_tabs_cache_titles = None
        _room_tabs_cache_ts = 0.0
    _invalidate_ws_cache()


def _rooms_worksheets(ss, all_ws=None, use_cache=False, prefetched=None):
    """The tabs that hold room rows, using 1 batch_get for all row-1 headers."""
    global _room_tabs_cache_ss, _room_tabs_cache_key, _room_tabs_cache_titles, _room_tabs_cache_ts
    forced = _forced_room_tabs()
    if forced:
        return [_get_or_create_tab(ss, title, ROOM_HEADERS) for title in forced]

    ss_key = getattr(ss, "id", id(ss))
    cached_titles = None
    if use_cache:
        with _room_tabs_cache_lock:
            if (
                _room_tabs_cache_ss is ss
                and _room_tabs_cache_key == ss_key
                and _room_tabs_cache_titles
                and (time.monotonic() - _room_tabs_cache_ts) < 60.0
            ):
                cached_titles = list(_room_tabs_cache_titles)
    if cached_titles:
        cached_ws = [_get_cached_ws(ss, t) for t in cached_titles]
        if all(w is not None for w in cached_ws):
            return cached_ws

    worksheets = all_ws if all_ws is not None else ss.worksheets()
    if not worksheets:
        return []
    for ws in worksheets:
        _set_cached_ws(ss, getattr(ws, "title", ""), ws)
    if cached_titles:
        by_title = {str(getattr(ws, "title", "")).strip(): ws for ws in worksheets}
        resolved = [by_title.get(t) for t in cached_titles]
        if all(w is not None for w in resolved):
            return resolved
    ranges = [f"'{ws.title}'!1:1" for ws in worksheets]
    # Cached titles only choose which data to prefetch. Fresh headers still
    # determine membership, including newly added or repurposed worksheets.
    known_titles = set(_cached_room_tab_titles(ss) or ()) if prefetched is not None else set()
    prefetch_titles = [str(ws.title).strip() for ws in worksheets
                       if str(ws.title).strip() in known_titles]
    ranges.extend(f"'{title}'!A:Z" for title in prefetch_titles)
    res = ss.values_batch_get(ranges)
    value_ranges = res.get("valueRanges", [])
    if len(value_ranges) != len(ranges):
        raise RuntimeError("Incomplete Sheet header snapshot.")

    if prefetched is not None:
        prefetched.update(zip(prefetch_titles, value_ranges[len(worksheets):]))

    found = []
    for ws, vr in zip(worksheets, value_ranges):
        vals = vr.get("values", [])
        headers = vals[0] if vals else []
        if _looks_like_rooms_tab(headers):
            found.append(ws)
    per_hostel = [ws for ws in found if str(ws.title).strip().lower() != "rooms"]
    result = per_hostel or found
    with _room_tabs_cache_lock:
        _room_tabs_cache_ss = ss
        _room_tabs_cache_key = ss_key
        _room_tabs_cache_titles = [str(ws.title).strip() for ws in result]
        _room_tabs_cache_ts = time.monotonic()
    return result


def _cached_room_tab_titles(ss):
    """Return cached room tab title strings without calling ss.worksheet(t) per tab."""
    ss_key = getattr(ss, "id", id(ss))
    with _room_tabs_cache_lock:
        if (
            _room_tabs_cache_ss is ss
            and _room_tabs_cache_key == ss_key
            and _room_tabs_cache_titles
            and (time.monotonic() - _room_tabs_cache_ts) < 60.0
        ):
            return list(_room_tabs_cache_titles)
    return None


def read_room_records(ss, use_cache=False):
    """Room rows from the single 'Rooms' tab OR one tab per hostel, in 1 batch_get."""
    titles = _cached_room_tab_titles(ss) if use_cache else None
    prefetched = {}
    if not titles:
        room_ws = _rooms_worksheets(ss, prefetched=prefetched)
        titles = [str(ws.title).strip() for ws in room_ws]
    missing = [title for title in titles if title not in prefetched]
    if missing:
        ranges = [f"'{title}'!A:Z" for title in missing]
        value_ranges = ss.values_batch_get(ranges).get("valueRanges", [])
        if len(value_ranges) != len(missing):
            raise RuntimeError("Incomplete room Sheet snapshot.")
        prefetched.update(zip(missing, value_ranges))

    by_key = {}
    for tab_name in titles:
        vr = prefetched[tab_name]
        for row in _rows_to_records(vr.get("values", [])):
            hostel = str(row.get("Hostel Name") or row.get("Hostel") or "").strip()
            if not hostel and tab_name.lower() not in ("rooms", "room", "all rooms"):
                hostel = tab_name
            room_no = _to_int(row.get("Room Number"), default=-1)
            if not hostel or room_no < 0:
                continue
            row["Hostel Name"] = hostel
            if dr.enabled() and (hostel, room_no) in by_key:
                raise ValueError("Duplicate room in inventory snapshot")
            by_key[(hostel, room_no)] = row
    return list(by_key.values())


def _room_tab_titles(ss):
    """Per-hostel room tabs to write into; [] means use the single 'Rooms' tab."""
    forced = _forced_room_tabs()
    if forced:
        return forced
    return [
        str(ws.title).strip()
        for ws in _rooms_worksheets(ss)
        if str(ws.title).strip().lower() != "rooms"
    ]


def _to_bool(val):
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes", "y")


def _to_int(val, default=0):
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _to_float(val):
    s = str(val or "").strip().replace(",", "")
    if not s:
        return None
    s = "".join(ch for ch in s if ch in "0123456789.-")
    try:
        return float(s) if s else None
    except ValueError:
        return None


def allocation_tab_names():
    """Worksheet titles that may hold the master Allocations rows."""
    names = []
    for title in [ALLOC_TAB] + ALLOC_TAB_ALIASES:
        t = str(title or "").strip()
        if t and t.lower() not in [n.lower() for n in names]:
            names.append(t)
    return names


def is_allocation_tab(tab_name, headers=None):
    """True when this webhook comes from the allocation worksheet."""
    hdr = {str(h).strip().lower() for h in (headers or [])}
    if "room number" in hdr and "hostel name" in hdr:
        has_mem = any(h.startswith("mem ") for h in hdr)
        if has_mem and "capacity" not in hdr and "payment id" not in hdr:
            return True
    name = str(tab_name or "").strip().lower()
    return bool(name) and name in {n.lower() for n in allocation_tab_names()}


def _alloc_worksheet(ss):
    """Return the existing allocation worksheet, preferring the configured title."""
    ss_key = getattr(ss, "id", id(ss))
    now = time.monotonic()
    with _ws_cache_lock:
        t_entry = _alloc_title_cache.get(ss_key)
        cached_title = t_entry[1] if (t_entry and t_entry[0] is ss and (now - t_entry[2]) < 60.0) else None
    if cached_title:
        ws = _get_cached_ws(ss, cached_title)
        if ws is not None:
            return ws
    for title in allocation_tab_names():
        ws = _get_cached_ws(ss, title)
        if ws is not None:
            with _ws_cache_lock:
                _alloc_title_cache[ss_key] = (ss, str(ws.title).strip(), time.monotonic())
            return ws
    for title in allocation_tab_names():
        try:
            ws = ss.worksheet(title)
            _set_cached_ws(ss, ws.title, ws)
            with _ws_cache_lock:
                _alloc_title_cache[ss_key] = (ss, str(ws.title).strip(), time.monotonic())
            return ws
        except Exception:
            continue
    return None


def _alloc_tab_title(ss):
    ss_key = getattr(ss, "id", id(ss))
    now = time.monotonic()
    with _ws_cache_lock:
        t_entry = _alloc_title_cache.get(ss_key)
        if t_entry and t_entry[0] is ss and (now - t_entry[2]) < 60.0:
            return t_entry[1]
    ws = _alloc_worksheet(ss)
    return str(ws.title).strip() if ws is not None else ALLOC_TAB


def read_allocations_snapshot(get_conn=None):
    """Read the complete allocations worksheet.

    Must be called OUTSIDE a database transaction that holds the allotment lock:
    it performs an external Google Sheets request. Callers pass the final rows to
    apply_allocation_sheet_snapshot() inside the protected transaction.
    """
    if not is_configured():
        return {"ok": False, "error": "Google Sheets is not configured."}
    lock_conn = _acquire_dist_sheet_lock(get_conn, try_only=False) if get_conn else None
    ss = None
    ws = None
    try:
        with _sheet_lock:
            ss = _get_spreadsheet()
            ws = _alloc_worksheet(ss)
            if ws is None:
                return {"ok": False, "error": "Allocations worksheet not found."}
            values = ws.get_all_values()
    except Exception as exc:
        if ss is not None and ws is not None:
            _invalidate_ws_cache(ss, getattr(ws, "title", None))
        log.exception("Failed to read allocation worksheet")
        return {"ok": False, "error": f"Cannot read Allocations worksheet: {exc}"}
    finally:
        if lock_conn:
            _release_dist_sheet_lock(lock_conn)

    headers = [str(h).strip() for h in (values[0] if values else [])]
    records = _rows_to_records(values)
    if not headers:
        headers = list(ALLOC_HEADERS)
    return {"ok": True, "headers": headers, "records": records,
            "tab": str(getattr(ws, "title", ALLOC_TAB))}


def _alloc_watermark_get(cur):
    try:
        cur.execute("SELECT value FROM public.sync_watermarks WHERE key = %s", ("alloc_sheet_edited_ms",))
        row = cur.fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def _alloc_watermark_set(cur, edited_at_ms):
    try:
        cur.execute(
            "INSERT INTO public.sync_watermarks (key, value, updated_at) VALUES (%s, %s, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
            ("alloc_sheet_edited_ms", int(edited_at_ms)),
        )
    except Exception:
        log.warning("sync_watermarks table unavailable; allocation webhook watermark not persisted")


def apply_allocation_sheet_snapshot(cur, records, edited_at_ms=None):
    """Safely reconcile the full allocation worksheet snapshot into Allocations.

    The workbook is an editor for committed allocations, not the source of truth.
    Participants that appear in the snapshot are validated and moved. Participants
    that disappear from the snapshot but have no valid destination are kept in
    their original room (an unfinished cut) instead of being deleted. Intentional
    removals require the row's "Confirm Delete" cell to contain DELETE.

    The caller must already hold the hospi_allot advisory lock and own the
    transaction. No external requests are made here.

    Returns a dict describing changed rooms, moves, preserved (unresolved) pids,
    validation errors and affected leader pids.
    """
    t0 = time.perf_counter()
    result = {
        "kind": "allocations", "ok": True, "changed": 0, "skipped_older": 0,
        "moved": [], "preserved": [], "errors": [], "statuses": [],
        "affected_leaders": [],
    }
    if edited_at_ms:
        try:
            wm = _alloc_watermark_get(cur)
            if int(edited_at_ms) < wm:
                result["skipped_older"] = 1
                return result
        except (TypeError, ValueError):
            pass

    # Room inventory and current committed allocations (authoritative base).
    cur.execute(
        'SELECT "Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", '
        '"Lock Put", "Cleaning" FROM Rooms'
    )
    rooms = {}
    for row in cur.fetchall():
        key = (str(row[0]).strip(), _to_int(row[1], default=-1))
        cap_raw = _to_int(row[3], default=0)
        bed_raw = max(0, _to_int(row[4], default=0))
        rooms[key] = {
            "type": str(row[2] or "").strip(),
            "capacity": cap_raw,
            "bed": bed_raw,
            "eff_cap": max(0, min(cap_raw, bed_raw, 5)),
            "lock_put": bool(row[5]),
            "cleaning": bool(row[6]),
        }

    cur.execute(
        'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" '
        'FROM Allocations'
    )
    db_rooms = {}
    for row in cur.fetchall():
        key = (str(row[0]).strip(), _to_int(row[1], default=-1))
        db_rooms[key] = [str(m).strip() if m else None for m in row[2:7]]

    cur.execute(
        'SELECT r."Email", r."Total Males", r."Total Females", leader."Email", r."Payment ID", r."Merged Into" FROM Registrations r LEFT JOIN Registrations leader ON leader."Payment ID"=r."Merged Into"'
    )
    regs = {}
    for pid, m, f, merged_into, internal_id, parent_id in cur.fetchall():
        regs[str(pid).strip()] = {
            "internal_id": internal_id, "parent_id": parent_id,
            "males": max(0, int(m or 0)),
            "females": max(0, int(f or 0)),
            "merged_into": str(merged_into).strip() if merged_into else None,
        }

    errors = []
    sheet_rooms = {}
    delete_rooms = set()
    seen_room_keys = set()
    for idx, rec in enumerate(records or [], start=2):
        hostel = str(rec.get("Hostel Name") or rec.get("Hostel") or "").strip()
        room_no = _to_int(rec.get("Room Number"), default=-1)
        mems = [str(rec.get(f"Mem {i}") or "").strip().lower() or None for i in range(1, 6)]
        confirm = " ".join(
            str(rec.get(k) or "").strip().lower()
            for k in ("Confirm Delete", "Confirm", "Action")
        ).strip()
        if not hostel and room_no < 0 and not any(mems):
            continue
        if not hostel or room_no < 0:
            errors.append({"row": idx, "error": "Hostel Name and Room Number are required"})
            continue
        key = (hostel, room_no)
        if key in seen_room_keys:
            errors.append({"row": idx, "room": f"{hostel} {room_no}",
                           "error": "Duplicate row for the same room"})
            continue
        seen_room_keys.add(key)

        if confirm in ("delete", "confirm delete", "remove", "confirm remove"):
            if any(mems):
                errors.append({"row": idx, "room": f"{hostel} {room_no}",
                               "error": "Confirm Delete row must not contain members"})
                continue
            delete_rooms.add(key)
            sheet_rooms[key] = []
            continue
        sheet_rooms[key] = [m for m in mems if m]

    # Static validation of every explicitly listed participant.
    target_by_pid = {}
    for key, mems in sheet_rooms.items():
        if key not in rooms:
            errors.append({"room": f"{key[0]} {key[1]}", "error": "Room is not in the validated hostel inventory"})
            continue
        meta = rooms[key]
        if mems and (not meta["cleaning"] or not meta["lock_put"] or meta["bed"] <= 0):
            errors.append({"room": f"{key[0]} {key[1]}", "error": "Room is not eligible (Cleaning / Lock Put / Bed count)"})
            continue
        for pid in mems:
            if pid not in regs:
                errors.append({"room": f"{key[0]} {key[1]}", "error": f"Unknown participant '{pid}'"})
                continue
            # A registration may legitimately hold beds in more than one room
            # (one group split across rooms), so only the registered bed counts
            # and room capacities below are used for duplicate prevention.
            target_by_pid.setdefault(pid, set()).add(key)

    if errors:
        result["ok"] = False
        result["errors"] = errors
        result["statuses"] = [
            {"room": e.get("room", ""), "sync_status": f"Error: {e['error']}"}
            for e in errors if e.get("room")
        ]
        return result

    moved_pids = set(target_by_pid.keys())
    # Preserve every currently committed participant who is absent from the
    # complete snapshot (unfinished cut) unless the row explicitly confirms a delete.
    preserved = set()
    deleted_pids = set()
    for key, mems in db_rooms.items():
        for pid in mems:
            if not pid or pid in moved_pids:
                continue
            if key in delete_rooms:
                deleted_pids.add(pid)
            else:
                preserved.add(pid)

    # Build the desired final state. Unmoved participants stay in their room.
    desired = {}
    all_keys = set(db_rooms.keys()) | set(sheet_rooms.keys())
    for key in all_keys:
        adding = list(sheet_rooms.get(key) or [])
        adding_set = set(adding)
        base = [
            m for m in (db_rooms.get(key) or [])
            if m and m not in moved_pids and m not in deleted_pids
            and key not in delete_rooms and m not in adding_set
        ]
        final = base + adding
        if final:
            desired[key] = final

    # Gender / registered-bed duplicate protection and destination capacity.
    bed_counts = {}
    for key, mems in desired.items():
        meta = rooms.get(key)
        if not meta:
            errors.append({"room": f"{key[0]} {key[1]}", "error": "Room is not in the validated hostel inventory"})
            continue
        if len(mems) > meta["eff_cap"]:
            errors.append({"room": f"{key[0]} {key[1]}",
                           "error": f"Room would hold {len(mems)} beds but effective capacity is {meta['eff_cap']}"})
        for pid in mems:
            bed_counts.setdefault(pid, {"Boys": 0, "Girls": 0})
            if meta["type"] in ("Boys", "Girls"):
                bed_counts[pid][meta["type"]] += 1

    allowed = {}
    for pid, info in regs.items():
        allowed[pid] = {"Boys": info["males"], "Girls": info["females"]}
    for pid, info in regs.items():
        leader = info.get("merged_into")
        if leader and leader in regs:
            allowed[leader]["Boys"] += info["males"]
            allowed[leader]["Girls"] += info["females"]

    for pid, counts in bed_counts.items():
        al = allowed.get(pid)
        if not al:
            errors.append({"error": f"Unknown participant '{pid}'"})
            continue
        for gender in ("Boys", "Girls"):
            if counts[gender] > al[gender]:
                errors.append({"error": f"Participant '{pid}' exceeds registered {gender.lower()} bed count "
                                        f"({counts[gender]} > {al[gender]})"})

    if errors:
        result["ok"] = False
        result["errors"] = errors
        result["statuses"] = [
            {"room": e.get("room", ""), "sync_status": f"Error: {e['error']}"}
            for e in errors if e.get("room")
        ]
        return result

    # Determine actual room changes (slot order is preserved for stable rows).
    def _norm(mems):
        return [m for m in (mems or []) if m]

    changed_keys = [
        key for key in all_keys
        if _norm(db_rooms.get(key)) != _norm(desired.get(key))
    ]
    if not changed_keys:
        result["preserved"] = sorted(preserved)
        pending_rooms = set()
        for key, mems in db_rooms.items():
            if any(m in preserved for m in mems if m):
                pending_rooms.add(key)
        result["statuses"] = [
            {"room": f"{h} {r}",
             "sync_status": "Pending transfer: original allocation kept"}
            for h, r in sorted(pending_rooms)
        ]
        if edited_at_ms:
            _alloc_watermark_set(cur, edited_at_ms)
        return result

    # Build move metadata before writing.
    old_locations = {}
    for key, mems in db_rooms.items():
        for pid in mems:
            if pid:
                old_locations.setdefault(pid, []).append(key)
    for pid in moved_pids:
        new_keys = sorted(target_by_pid.get(pid) or [])
        old = old_locations.get(pid, [])
        if set(old) != set(new_keys):
            result["moved"].append({
                "payment_id": regs[pid]["internal_id"],
                "from": [f"{h} {r}" for h, r in old],
                "to": ", ".join(f"{h} {r}" for h, r in new_keys) or None,
            })

    # Atomic replacement of the allocation rows inside the caller's transaction.
    cur.execute("DELETE FROM Allocations")
    insert_rows = []
    for key, mems in desired.items():
        slots = list(mems[:5]) + [None] * max(0, 5 - len(mems[:5]))
        insert_rows.append((key[0], key[1], *slots))
    if insert_rows:
        cur.executemany(
            'INSERT INTO Allocations ("Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s)',
            insert_rows,
        )

    leaders = set()
    for pid in (moved_pids | preserved | deleted_pids):
        info = regs.get(pid) or {}
        leaders.add(info.get("parent_id") or info.get("internal_id"))
    result["affected_leaders"] = sorted(p for p in leaders if p)
    result["preserved"] = sorted(preserved)
    result["deleted"] = sorted(deleted_pids)
    result["changed"] = len(changed_keys)
    result["changed_rooms"] = [f"{h} {r}" for h, r in changed_keys]
    result["statuses"] = [
        {"room": f"{h} {r}", "sync_status": "Synced"} for h, r in changed_keys
    ]
    if edited_at_ms:
        _alloc_watermark_set(cur, edited_at_ms)
    log.info(
        "TIMING_SYNC op=sheet_allocation_transfer rows=%d changed=%d moved=%d preserved=%d db_ms=%.2f",
        len(records or []), result["changed"], len(result["moved"]), len(preserved),
        (time.perf_counter() - t0) * 1000,
    )
    return result


_alloc_state_lock = threading.Lock()
_alloc_running = False
_alloc_dirty = False


def _compute_full_rooms(cur):
    """Return set of (hostel, room_number) that have >0 capacity and 0 free beds."""
    cur.execute(
        'SELECT r."Hostel Name", r."Room Number", r."Capacity", r."Bed", '
        'a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5" '
        'FROM Rooms r '
        'LEFT JOIN Allocations a '
        'ON a."Hostel Name" = r."Hostel Name" AND a."Room Number" = r."Room Number"'
    )
    full_rooms = set()
    for row in cur.fetchall():
        hostel = str(row[0] or "").strip()
        room_no = _to_int(row[1], default=-1)
        if not hostel or room_no < 0:
            continue
        cap_raw = _to_int(row[2], default=0)
        bed_val = max(0, _to_int(row[3], default=0))
        eff_cap = max(0, min(cap_raw, bed_val, 5))
        used = sum(1 for m in row[4:9] if m)
        if eff_cap > 0 and used >= eff_cap:
            full_rooms.add((hostel, room_no))
    return full_rooms


_last_reg_color_sig = None


def _get_allotted_emails(cur):
    """Return set of all committed allotted registered emails, including merged group members."""
    cur.execute('SELECT "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" FROM Allocations')
    direct = set()
    for row in cur.fetchall():
        for m in row:
            if m and str(m).strip():
                direct.add(str(m).strip())
    if not direct:
        return set()
    cur.execute('SELECT "Email", "Payment ID", "Merged Into" FROM Registrations')
    registrations = cur.fetchall()
    roots = {parent or pid for email, pid, parent in registrations if email in direct}
    return direct | {email for email, pid, parent in registrations
                     if email and (parent or pid) in roots}



def _apply_row_colors_for_tab(ss, ws, values, row_is_green):
    """Apply light green background to flagged rows and clear others using minimal repeatCell requests."""
    if not hasattr(ss, "batch_update") or not callable(ss.batch_update):
        return
    sheet_id = getattr(ws, "id", None)
    if sheet_id is None or len(values) < 2:
        return
    num_cols = max((len(r) for r in values), default=1)
    num_cols = max(num_cols, 13)
    green_bg = {"red": 0.7176, "green": 0.8824, "blue": 0.8039}
    requests = []
    i = 0
    while i < len(row_is_green):
        start_row, flag = row_is_green[i]
        end_row = start_row + 1
        while i + 1 < len(row_is_green) and row_is_green[i + 1][0] == end_row and row_is_green[i + 1][1] == flag:
            i += 1
            end_row += 1
        fmt = {"backgroundColor": green_bg} if flag else {}
        requests.append({
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": start_row,
                    "endRowIndex": end_row,
                    "startColumnIndex": 0,
                    "endColumnIndex": num_cols,
                },
                "cell": {"userEnteredFormat": fmt},
                "fields": "userEnteredFormat.backgroundColor",
            }
        })
        i += 1
    if requests:
        ss.batch_update({"requests": requests})


def _sync_registrations_green_colors(ss, allotted_pids, force=False):
    """Highlight allotted registration rows in light green without reordering Registrations."""
    global _last_reg_color_sig
    if not hasattr(ss, "batch_update") or not callable(ss.batch_update):
        return
    sig = (getattr(ss, "id", id(ss)), frozenset(allotted_pids))
    if not force and _last_reg_color_sig == sig:
        return
    try:
        ws = _get_cached_ws(ss, "Registrations")
        if ws is None:
            try:
                ws = ss.worksheet("Registrations")
            except Exception:
                if dr.enabled():
                    raise
                return
            _set_cached_ws(ss, "Registrations", ws)
        vals = ws.get_all_values()
        if len(vals) < 2:
            _last_reg_color_sig = sig
            return
        headers = [str(h).strip() for h in vals[0]]
        if "Email" not in headers:
            return
        pid_col = headers.index("Email")
        row_flags = []
        for r_idx, row in enumerate(vals[1:], start=1):
            if not any(str(c).strip() for c in row):
                continue
            pid = str(row[pid_col]).strip().lower() if len(row) > pid_col else ""
            row_flags.append((r_idx, bool(pid and pid in allotted_pids)))
        _apply_row_colors_for_tab(ss, ws, vals, row_flags)
        _last_reg_color_sig = sig
    except Exception:
        _invalidate_ws_cache(ss, "Registrations")
        if dr.enabled():
            raise
        log.debug("Failed to update Registrations green highlighting", exc_info=True)


def _sync_room_full_colors(ss, full_rooms):
    """Highlight fully booked room rows green (and clear non-full rows) in each hostel tab."""
    global _last_full_color_sig
    if not hasattr(ss, "batch_update") or not callable(ss.batch_update):
        return
    sig = (getattr(ss, "id", id(ss)), frozenset(full_rooms))
    if _last_full_color_sig == sig and dr.replaying.get() is None:
        return
    try:
        room_ws = _rooms_worksheets(ss, use_cache=True)
        if not room_ws:
            return
        ranges = [f"'{ws.title}'!A:Z" for ws in room_ws]
        res = ss.values_batch_get(ranges)
        value_ranges = res.get("valueRanges", [])
        if dr.enabled() and len(value_ranges) != len(room_ws):
            raise ValueError("Incomplete room color snapshot")

        green_bg = {"red": 0.7176, "green": 0.8824, "blue": 0.8039}
        requests = []
        for ws, vr in zip(room_ws, value_ranges):
            sheet_id = getattr(ws, "id", None)
            if sheet_id is None:
                continue
            vals = vr.get("values", [])
            if len(vals) < 2:
                continue
            headers = [str(h).strip() for h in vals[0]]
            num_cols = max(len(headers), 8)
            tab_name = str(ws.title).strip()

            row_states = []
            for r_idx, row in enumerate(vals[1:], start=1):
                if not any(str(c).strip() for c in row):
                    continue
                rec = {
                    headers[i]: (row[i] if i < len(row) else "")
                    for i in range(len(headers))
                    if headers[i]
                }
                hostel = str(rec.get("Hostel Name") or rec.get("Hostel") or "").strip()
                if not hostel and tab_name.lower() not in ("rooms", "room", "all rooms"):
                    hostel = tab_name
                room_no = _to_int(rec.get("Room Number"), default=-1)
                if not hostel or room_no < 0:
                    continue
                row_states.append((r_idx, (hostel, room_no) in full_rooms))

            # Group consecutive rows with identical state to minimize API requests
            i = 0
            while i < len(row_states):
                start_row, is_full = row_states[i]
                end_row = start_row + 1
                while i + 1 < len(row_states) and row_states[i + 1][0] == end_row and row_states[i + 1][1] == is_full:
                    i += 1
                    end_row += 1
                fmt = {"backgroundColor": green_bg} if is_full else {}
                requests.append({
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": start_row,
                            "endRowIndex": end_row,
                            "startColumnIndex": 0,
                            "endColumnIndex": num_cols,
                        },
                        "cell": {"userEnteredFormat": fmt},
                        "fields": "userEnteredFormat.backgroundColor",
                    }
                })
                i += 1

        if requests:
            ss.batch_update({"requests": requests})
        _last_full_color_sig = sig
    except Exception:
        _invalidate_room_tabs_cache()
        if dr.enabled():
            raise
        log.debug("Failed to update hostel tab full-room colors", exc_info=True)


def _read_allocation_state(get_conn):
    """Read current allocation rows plus the allotments sync version."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" '
            'FROM Allocations ORDER BY "Hostel Name", "Room Number"'
        )
        rows = [[("" if v is None else v) for v in row] for row in cur.fetchall()]
        cur.execute("SELECT version FROM public.sync_state WHERE key = 'allotments'")
        version_row = cur.fetchone()
        version = int(version_row[0]) if version_row else 1
        return rows, version
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _pushed_allocation_version_get(cur):
    try:
        cur.execute("SELECT value FROM public.sync_watermarks WHERE key = %s", ("alloc_pushed_version",))
        row = cur.fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def _pushed_allocation_version_set(cur, version):
    try:
        cur.execute(
            "INSERT INTO public.sync_watermarks (key, value, updated_at) VALUES (%s, %s, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
            ("alloc_pushed_version", int(version)),
        )
    except Exception:
        pass


def _normalized_allocation_map(rows):
    """Normalize raw allocation rows/records to {(hostel, room): (members...)}."""
    out = {}
    for row in rows or []:
        if isinstance(row, dict):
            hostel = str(row.get("Hostel Name") or "").strip()
            room_no = _to_int(row.get("Room Number"), default=-1)
            mems = [str(row.get(f"Mem {i}") or "").strip().lower() or None for i in range(1, 6)]
        else:
            if not row:
                continue
            hostel = str(row[0] or "").strip()
            room_no = _to_int(row[1], default=-1)
            mems = [str(m or "").strip().lower() or None for m in list(row)[2:7]]
        if not hostel or room_no < 0:
            continue
        out[(hostel, room_no)] = tuple(m for m in mems if m)
    return out


def summary_image(rows):
    width = len(ALLOTTED_HEADERS)
    return sorted([str(v) if v is not None else "" for v in (list(row) + [""] * width)[:width]]
                  for row in rows if any(row[:width]))


def registration_input_digest(records):
    return dr.digest(sorted([str(r.get(k) or "").strip() for k in REG_HEADERS
                             if k not in ("QR Generated","Merged Into")] for r in records))


def registration_image(records):
    return {str(r["Email"]).strip().lower(): [str(r.get(k) or "").strip() for k in ("QR Generated","Merged Into")]
            for r in records if r.get("Email")}


def _read_allotments_version(get_conn):
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT version FROM public.sync_state WHERE key = 'allotments'")
        row = cur.fetchone()
        return int(row[0]) if row else 1
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _enqueue_corrective_allocation_push(get_conn):
    """A newer committed allocation appeared while we wrote: push again."""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        enqueue_outbox(cur, "allocations")
        conn.commit()
        wake_outbox_worker(get_conn)
    except Exception:
        log.exception("Could not enqueue corrective allocation push")
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


@dr.sheet_writer
def _push_allocations_sync(get_conn, claim_ctx=None):
    alloc_rows, ver_before = _read_allocation_state(get_conn)
    full_rooms = set()
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        full_rooms = _compute_full_rooms(cur)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    lock_conn = _acquire_dist_sheet_lock(get_conn, try_only=False)
    ver_written = ver_before
    try:
        with _sheet_lock:
            if not _verify_active_claim(get_conn, claim_ctx):
                raise StaleOutboxClaimError("Allocations outbox claim expired or superseded")
            # Never write a snapshot that a manual spreadsheet transfer has already
            # superseded while this job was waiting for the Sheets lock.
            current_ver = _read_allotments_version(get_conn)
            if current_ver is not None and current_ver != ver_before:
                alloc_rows, ver_before = _read_allocation_state(get_conn)
            ver_written = ver_before
            ss = _get_spreadsheet()
            title = _alloc_tab_title(ss)
            ws = _get_or_create_tab(ss, title, ALLOC_HEADERS)
            db_map = _normalized_allocation_map(alloc_rows)
            try:
                existing_vals = ws.get_all_values()
            except Exception:
                _invalidate_ws_cache(ss, title)
                raise
            sheet_map = _normalized_allocation_map(_rows_to_records(existing_vals))
            conn_v = None
            allotted_pids = set()
            try:
                conn_v = get_conn()
                cur_v = conn_v.cursor()
                if dr.enabled():
                    current = dr.allocation_image(sheet_map)
                    if current != dr.allocation_image(db_map) and current != dr.baseline(cur_v, "allocations"):
                        raise IncomingAllocationEditPending("Unreconciled spreadsheet allocation edit")
                last_pushed = _pushed_allocation_version_get(cur_v)
                allotted_pids = _get_allotted_emails(cur_v)
                conn_v.rollback()
            finally:
                if conn_v is not None:
                    try:
                        conn_v.close()
                    except Exception:
                        pass
            # If the DB has not changed since our last successful push, any
            # difference in the worksheet is an unprocessed organizer edit.
            # Never clear it; let the webhook apply it first and then push back.
            if not dr.enabled() and sheet_map != db_map and int(last_pushed or 0) == int(ver_before):
                raise IncomingAllocationEditPending(
                    "Allocations worksheet has an unprocessed manual edit; push deferred"
                )
            padded = [list(r) + [""] * max(0, len(ALLOC_HEADERS) - len(r)) for r in alloc_rows]
            try:
                while len(padded) < max(0, len(existing_vals) - 1):
                    padded.append([""] * len(ALLOC_HEADERS))
                ws.update("A1", [ALLOC_HEADERS] + padded, value_input_option="USER_ENTERED")
            except Exception:
                _invalidate_ws_cache(ss, title)
                raise
            _sync_room_full_colors(ss, full_rooms)
            _sync_registrations_green_colors(ss, allotted_pids, force=dr.replaying.get() is not None)
    finally:
        _release_dist_sheet_lock(lock_conn)
    after_ver = _read_allotments_version(get_conn)
    if after_ver is not None and after_ver != ver_written:
        _enqueue_corrective_allocation_push(get_conn)
    conn_mark = None
    try:
        conn_mark = get_conn()
        cur_mark = conn_mark.cursor()
        if dr.enabled():
            dr.save(cur_mark, "allocations", dr.allocation_image(db_map))
        _pushed_allocation_version_set(cur_mark, ver_written)
        conn_mark.commit()
    except Exception:
        if conn_mark is not None:
            try:
                conn_mark.rollback()
            except Exception:
                pass
        if dr.enabled():
            raise
    finally:
        if conn_mark is not None:
            try:
                conn_mark.close()
            except Exception:
                pass


def push_allocations_updates(get_conn, touched_rooms):
    """Push sorted Allocations rows (grouped by Hostel Name, then Room Number) to Google Sheets."""
    global _alloc_running, _alloc_dirty
    if not is_configured() or not touched_rooms:
        return

    with _alloc_state_lock:
        _alloc_dirty = True
        if _alloc_running:
            return
        _alloc_running = True

    def _run():
        global _alloc_running, _alloc_dirty
        try:
            while True:
                with _alloc_state_lock:
                    if not _alloc_dirty:
                        _allotted = False
                        _alloc_running = False
                        return
                    _alloc_dirty = False
                try:
                    _push_allocations_sync(get_conn)
                except IncomingAllocationEditPending:
                    log.info("Allocation push deferred: worksheet has an unprocessed manual edit")
                except Exception as exc:
                    log.exception("Failed to push allocations to Google Sheets; queuing retry")
                    _record_failed_push("allocations", None, exc, get_conn=get_conn)
        finally:
            with _alloc_state_lock:
                _alloc_running = False

    _run_push(_run)


def _build_allotted_rows(cur):
    """Build rows for the 'Allotted Rooms' summary sheet from live Allocations + Registrations."""
    cur.execute(
        'SELECT "Payment ID", "Merged Into" FROM Registrations WHERE "Merged Into" IS NOT NULL'
    )
    parent_map = {r[0]: r[1] for r in cur.fetchall() if r[1]}

    cur.execute('SELECT "Email", "Payment ID" FROM Registrations WHERE "Email" IS NOT NULL')
    email_ids = dict(cur.fetchall())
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
                member_pid = email_ids[m]
                root_pid = parent_map.get(member_pid, member_pid)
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
        'SELECT "Merged Into", "Payment ID", "Name", "Total Males", "Total Females", "Email" '
        'FROM Registrations WHERE "Merged Into" = ANY(%s) ORDER BY "Payment ID"',
        (pids,),
    )
    merged_map = {}
    for leader_pid, m_pid, m_name, mm, mf, member_email in cur.fetchall():
        merged_map.setdefault(leader_pid, []).append({
            "email": member_email,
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
        merged_str = ", ".join(f"{m['name']} ({m['email']})" for m in merged)
        rooms_list = by_pid[pid]
        rooms_str = ", ".join(f"{r['hostel']} - {r['room']} ({r['beds']} beds)" for r in rooms_list)
        pwds_str = ", ".join(f"{r['hostel']} {r['room']}: {r['password']}" for r in rooms_list if r["password"])
        linfo = log_map.get(pid, {})
        rows.append([
            email,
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


def replace_owned_columns(ss, ws, rows):
    # updateCells clears only userEnteredValue inside the supplied grid range,
    # including obsolete trailing rows. Formatting and other columns survive.
    requests = []
    if len(rows) > ws.row_count:
        requests.append({"appendDimension":{"sheetId":ws.id,"dimension":"ROWS",
                                             "length":len(rows)-ws.row_count}})
    grid = {"sheetId":ws.id,"startRowIndex":0,"startColumnIndex":0,"endColumnIndex":len(rows[0])}
    cells = [{"values":[{"userEnteredValue": {"numberValue":v} if isinstance(v,(int,float))
                        else {"stringValue":str(v or "")}} for v in row]} for row in rows]
    requests.append({"updateCells":{"range":grid,"rows":cells,"fields":"userEnteredValue"}})
    ss.batch_update({"requests":requests})


@dr.sheet_writer
def _push_allotted_sync(get_conn, claim_ctx=None):
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        rows = _build_allotted_rows(cur)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    lock_conn = _acquire_dist_sheet_lock(get_conn, try_only=False)
    try:
        with _sheet_lock:
            if not _verify_active_claim(get_conn, claim_ctx):
                raise StaleOutboxClaimError("Allotted Rooms outbox claim expired or superseded")
            ss = _get_spreadsheet()
            ws = _get_or_create_tab(ss, ALLOTTED_TAB, ALLOTTED_HEADERS)
            try:
                if dr.enabled():
                    old = summary_image(ws.get_all_values()[1:])
                    desired = summary_image(rows)
                    with dr.transaction(get_conn) as cur:
                        base = dr.baseline(cur,"summary")
                    if old != desired and old != base and (base is not None or old):
                        raise ValueError("Allotted Rooms differs from last confirmed output")
                    replace_owned_columns(ss, ws, [ALLOTTED_HEADERS] + rows)
                    with dr.transaction(get_conn) as cur:
                        dr.save(cur,"summary",desired)
                    return
                else:
                    ws.clear()
                ws.update("A1", [ALLOTTED_HEADERS] + rows, value_input_option="USER_ENTERED")
            except Exception:
                _invalidate_ws_cache(ss, ALLOTTED_TAB)
                raise
    finally:
        _release_dist_sheet_lock(lock_conn)


def push_reset_updates(get_conn, cleared_merged_pids=None):
    """Clear Allotments, Allotted Rooms, Merged Into, and green room colors in Google Sheets."""
    if not is_configured():
        return
    if cleared_merged_pids:
        push_registration_updates(get_conn, cleared_merged_pids)
    try:
        _push_allocations_sync(get_conn)
    except Exception as exc:
        log.exception("Failed to clear Allotments tab on reset; queuing retry")
        _record_failed_push("allocations", None, exc, get_conn=get_conn)
    try:
        _push_allotted_sync(get_conn)
    except Exception as exc:
        log.exception("Failed to clear Allotted Rooms tab on reset; queuing retry")
        _record_failed_push("allotted_rooms", None, exc, get_conn=get_conn)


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
                try:
                    _push_allotted_sync(get_conn)
                except Exception as exc:
                    log.exception("Failed to push Allotted Rooms tab to Google Sheets; queuing retry")
                    _record_failed_push("allotted_rooms", None, exc, get_conn=get_conn)
        finally:
            with _allotted_state_lock:
                _allotted_running = False

    _run_push(_run)


@dr.sheet_writer
def _push_registrations_sync(get_conn, targets, claim_ctx=None):
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        if registrations_from_csv(cur):
            return
        cur.execute(
            'SELECT r."Email", r."QR Generated", leader."Email" '
            'FROM Registrations r LEFT JOIN Registrations leader ON leader."Payment ID"=r."Merged Into" '
            'WHERE r."Payment ID" = ANY(%s)',
            (targets,),
        )
        db_map = {
            row[0].strip(): {
                "QR Generated": "" if row[1] is None else str(row[1]),
                "Merged Into": "" if row[2] is None else str(row[2]),
            }
            for row in cur.fetchall() if row[0]
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if not db_map:
        return

    with _sheet_lock:
        if not _verify_active_claim(get_conn, claim_ctx):
            raise StaleOutboxClaimError("Registrations outbox claim expired or superseded")
        ss = _get_spreadsheet()
        ws = _get_or_create_tab(ss, "Registrations", REG_HEADERS)
        try:
            all_vals = ws.get_all_values()
            if not all_vals:
                if dr.enabled():
                    raise ValueError("Registration output is missing")
                return
            if dr.enabled():
                actual = registration_image(_rows_to_records(all_vals))
                with dr.transaction(get_conn) as cur:
                    base = dr.baseline(cur,"registrations") or {}
                for pid, fields in db_map.items():
                    target = [fields["QR Generated"], fields["Merged Into"]]
                    if pid not in actual or actual[pid] not in (base.get(pid),target):
                        raise ValueError("Conflicting spreadsheet registration " + pid)
            headers = all_vals[0]
            for col_name in ("QR Generated", "Merged Into"):
                if col_name not in headers:
                    headers.append(col_name)
                    ws.update(rowcol_to_a1(1, len(headers)), [[col_name]])

            pid_col = headers.index("Email")
            qr_col = headers.index("QR Generated") + 1
            merge_col = headers.index("Merged Into") + 1

            updates = []
            for r_i, row in enumerate(all_vals[1:], start=2):
                if len(row) > pid_col:
                    pid = row[pid_col].strip().lower()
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
                if dr.enabled():
                    with dr.transaction(get_conn) as cur:
                        previous = dr.baseline(cur,"registrations") or {}
                        previous.update({pid:[v["QR Generated"],v["Merged Into"]] for pid,v in db_map.items()})
                        dr.save(cur,"registrations",previous)
        except Exception:
            _invalidate_ws_cache(ss, "Registrations")
            raise


def push_registration_updates(get_conn, pids):
    """Push 'QR Generated' and 'Merged Into' updates for pids to the Registrations sheet tab."""
    if not is_configured() or not pids:
        return

    targets = [str(p).strip() for p in dict.fromkeys(pids) if str(p).strip()]
    if not targets:
        return

    def _run():
        try:
            _push_registrations_sync(get_conn, targets)
        except Exception as exc:
            log.exception("Failed to push registration updates to Google Sheets; queuing retry")
            _record_failed_push("registrations", targets, exc, get_conn=get_conn)

    _run_push(_run)


def _run_pull_once(get_conn, max_age=0.0, include_allocations=True):
    global _last_pull_ts
    # Never read the sheet while one of our own pushes is still in flight.
    deadline = time.monotonic() + 5.0
    with _push_cond:
        while _pending_pushes > 0:
            left = deadline - time.monotonic()
            if left <= 0:
                return {"synced": False, "reason": "Sheet push in progress."}
            _push_cond.wait(left)
    with _pull_lock:
        if max_age > 0 and _last_pull_ts > 0 and (time.monotonic() - _last_pull_ts) < max_age:
            return {"synced": False, "reason": "Sheet data is already fresh."}
        lock_conn = _acquire_dist_sheet_lock(get_conn, try_only=True)
        if lock_conn is False:
            return {"synced": False, "reason": "Another worker is syncing Sheets."}
        def _do_pull():
            conn = None
            try:
                conn = get_conn()
                return sync_all_from_sheet(conn, include_allocations=include_allocations, room_max_age=max_age and PULL_INTERVAL_SEC)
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

        try:
            with _discovery_lock:
                counts = _run_sync_deadlock_retry(_do_pull)
            _last_pull_ts = time.monotonic()
            return {"synced": True, **counts}
        except Exception as e:
            log.exception("Failed to pull Google Sheet into DB")
            return {"synced": False, "error": str(e)}
        finally:
            _release_dist_sheet_lock(lock_conn)


def pull_sheet_to_db(get_conn, force=False, min_interval=None):
    """Pull Google Sheet -> PostgreSQL (non-blocking background refresh unless force=True)."""
    global _pull_in_flight
    if not is_configured():
        return {"synced": False, "reason": "Google Sheets not configured."}

    if dr.enabled() and dr.status(get_conn)["mode"] != "NORMAL":
        return {"synced": False, "reason": "Inbound Sheets updates suspended."}
    interval = PULL_INTERVAL_SEC if min_interval is None else float(min_interval)
    if not force:
        with _pull_spawn_lock:
            now = time.monotonic()
            if (
                (_last_pull_ts > 0 and (now - _last_pull_ts) < interval)
                or _pull_lock.locked()
                or _pull_in_flight
            ):
                return {"synced": False, "reason": "Recently synced."}
            with _alloc_state_lock:
                alloc_push_pending = _alloc_dirty or _alloc_running
            with _retry_lock:
                alloc_retry_pending = any(j["kind"] == "allocations" for j in _retry_queue)
            inc_alloc = not (alloc_push_pending or alloc_retry_pending)
            _pull_in_flight = True

        def _bg_pull():
            global _pull_in_flight
            try:
                _run_pull_once(get_conn, max_age=interval, include_allocations=inc_alloc)
            finally:
                with _pull_spawn_lock:
                    _pull_in_flight = False

        threading.Thread(
            target=_bg_pull,
            daemon=True,
        ).start()
        return {"synced": False, "reason": "Background sync started."}

    return _run_pull_once(get_conn, include_allocations=True)


def refresh_from_sheet(get_conn, max_age=0.0, wait_seconds=5.0):
    """Sheet -> DB pull *now*, for callers that are about to decide room beds.

    max_age > 0 skips the pull when the last successful pull is newer than that,
    so display endpoints stay live without hammering the Sheets API.
    Returns the same shape as pull_sheet_to_db(force=True).
    """
    if not is_configured():
        return {"synced": False, "reason": "Google Sheets not configured."}

    if max_age > 0 and _last_pull_ts > 0 and (time.monotonic() - _last_pull_ts) < max_age:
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

    return _run_pull_once(get_conn, max_age=max_age, include_allocations=False)


_last_rooms_pull_ts = 0.0
_rooms_pull_lock = threading.Lock()


DEFAULT_FILL_ORDER = {
    "Boys": ["Hostel 16A", "Hostel 15A", "Hostel 4"],
    "Girls": ["Hostel 16C", "H10"],
}


def append_new_hostels_to_fill_order(cur, hostel_types, prune_missing=True):
    """Sync app_settings fill_order with current Rooms: append new hostels, remove deleted or switched-gender ones."""
    cur.execute('SELECT DISTINCT "Hostel Name", "Hostel Type" FROM Rooms WHERE "Hostel Type" IN (\'Boys\', \'Girls\')')
    actual_by_type = {"Boys": set(), "Girls": set()}
    for h, t in cur.fetchall():
        if h and t in actual_by_type:
            actual_by_type[t].add(str(h).strip())

    cur.execute("SELECT value FROM public.app_settings WHERE key = 'fill_order'")
    row = cur.fetchone()
    fill_order = {
        "Boys": list(DEFAULT_FILL_ORDER["Boys"]),
        "Girls": list(DEFAULT_FILL_ORDER["Girls"]),
    }
    if row and row[0]:
        try:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                for g in ("Boys", "Girls"):
                    if isinstance(parsed.get(g), list):
                        fill_order[g] = [str(h).strip() for h in parsed[g] if str(h).strip()]
        except Exception:
            pass

    changed = False
    if prune_missing and (actual_by_type["Boys"] or actual_by_type["Girls"]):
        for g in ("Boys", "Girls"):
            filtered = [h for h in fill_order[g] if h in actual_by_type[g]]
            if filtered != fill_order[g]:
                fill_order[g] = filtered
                changed = True

    seen = {
        "Boys": set(fill_order["Boys"]),
        "Girls": set(fill_order["Girls"]),
    }
    added = []
    for hname, htype in sorted(set((str(h).strip(), str(t).strip()) for h, t in (hostel_types or []) if h and t in ("Boys", "Girls"))):
        if hname not in seen[htype]:
            fill_order[htype].append(hname)
            seen[htype].add(hname)
            added.append((hname, htype))
            changed = True

    if changed:
        cur.execute(
            "INSERT INTO public.app_settings (key, value, updated_at) "
            "VALUES ('fill_order', %s, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
            (json.dumps(fill_order),),
        )
    return added


def _upsert_room_records_diff(cur, room_records, edited_at_ms=None, return_details=False):
    """Upsert room rows into DB only when values actually changed."""
    t0 = time.perf_counter()
    hostels_in_batch = sorted({
        str(rm.get("Hostel Name", "")).strip()
        for rm in (room_records or [])
        if str(rm.get("Hostel Name", "")).strip()
    })
    scoped = 0 < len(room_records or []) <= 25 and len(hostels_in_batch) > 0
    if scoped:
        ph = ", ".join(["%s"] * len(hostels_in_batch))
        cur.execute(
            'SELECT "Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", '
            '"Lock Put", "Password", "Cleaning", "sheet_updated_at" '
            f'FROM Rooms WHERE "Hostel Name" IN ({ph})',
            tuple(hostels_in_batch),
        )
    else:
        cur.execute(
            'SELECT "Hostel Name", "Room Number", "Hostel Type", "Capacity", "Bed", '
            '"Lock Put", "Password", "Cleaning", "sheet_updated_at" '
            'FROM Rooms'
        )
    existing = {}
    for row in cur.fetchall():
        key = (str(row[0]).strip(), _to_int(row[1], default=-1))
        existing[key] = {
            "type": row[2],
            "cap": int(row[3]),
            "bed": _to_int(row[4], default=0),
            "lock_put": bool(row[5]),
            "pwd": row[6],
            "cleaning": bool(row[7]),
            "sheet_updated_at": row[8],
        }
    t_rooms = time.perf_counter()

    occupied = {}
    if room_records:
        if scoped:
            ph = ", ".join(["%s"] * len(hostels_in_batch))
            cur.execute(
                'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" '
                f'FROM Allocations WHERE "Hostel Name" IN ({ph})',
                tuple(hostels_in_batch),
            )
        else:
            cur.execute(
                'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" '
                'FROM Allocations'
            )
        for row in cur.fetchall():
            key = (str(row[0]).strip(), _to_int(row[1], default=-1))
            cnt = sum(1 for m in row[2:] if m and str(m).strip())
            occupied[key] = occupied.get(key, 0) + cnt
    t_allocs = time.perf_counter()

    edited_dt = None
    if edited_at_ms:
        edited_dt = datetime.fromtimestamp(float(edited_at_ms) / 1000.0, tz=timezone.utc).replace(tzinfo=None)

    changed_params = []
    zero_bed_rooms = []
    skipped_older = 0
    statuses = []
    errors = []

    for rm in room_records:
        hostel = str(rm.get("Hostel Name", "")).strip()
        room_no = _to_int(rm.get("Room Number"), default=-1)
        if not hostel or room_no < 0:
            continue
        prev = existing.get((hostel, room_no))
        if edited_dt and prev and prev["sheet_updated_at"]:
            try:
                prev_dt = prev["sheet_updated_at"]
                if not hasattr(prev_dt, "timestamp"):
                    prev_dt = datetime.fromisoformat(str(prev_dt).replace("Z", ""))
                if edited_dt < prev_dt:
                    skipped_older += 1
                    continue
            except Exception:
                pass

        used_beds = occupied.get((hostel, room_no), 0)

        cap_raw = str(rm.get("Capacity") or rm.get("Beds") or "").strip()
        cap_parsed = _to_int(cap_raw, default=-1)
        bed_raw = rm.get("Bed")
        bed_parsed = max(0, _to_int(bed_raw, default=0))
        if prev and bed_parsed == 0 and prev["bed"] != 0:
            zero_bed_rooms.append((edited_dt, hostel, room_no))
            prev["bed"] = 0

        raw_type = str(rm.get("Hostel Type") or rm.get("Type") or "").strip().lower()
        type_err = None
        if raw_type in ("girls", "girl", "female", "f"):
            htype = "Girls"
        elif raw_type in ("boys", "boy", "male", "m"):
            htype = "Boys"
        elif raw_type == "":
            htype = (prev["type"] if prev else None) or "Boys"
        else:
            htype = (prev["type"] if prev else None) or "Boys"
            type_err = f"Invalid Hostel Type '{raw_type}'"

        if prev is None and (
            cap_parsed < 1
            or raw_type not in ("boys", "boy", "male", "m", "girls", "girl", "female", "f")
        ):
            if return_details:
                err_msg = type_err or "Invalid Capacity or Hostel Type"
                statuses.append({"hostel": hostel, "room": room_no, "sync_status": f"Error: {err_msg}", "error": err_msg})
                errors.append({"hostel": hostel, "room": room_no, "error": err_msg})
            continue

        err_msg = None
        if cap_parsed < 1 or bed_parsed < 0:
            err_msg = "Invalid Capacity or Bed count"
        elif type_err:
            err_msg = type_err
        elif used_beds > 0 and prev and prev["type"] != htype:
            err_msg = f"Room has {used_beds} allotted bed(s); cannot change Hostel Type"
        else:
            eff_cap = min(cap_parsed, bed_parsed, 5)
            # Bed=0 disables new allotments; it must not evict existing occupants.
            if used_beds > min(cap_parsed, 5) or (bed_parsed > 0 and used_beds > eff_cap):
                err_msg = f"{used_beds} beds already allotted (min effective capacity {used_beds})"

        if err_msg:
            if return_details:
                statuses.append({"hostel": hostel, "room": room_no, "sync_status": f"Error: {err_msg}", "error": err_msg})
            errors.append({"hostel": hostel, "room": room_no, "error": err_msg})
            continue

        cap = cap_parsed
        bed = bed_parsed
        pwd = str(rm.get("Password") or rm.get("Room Password") or "").strip() or None
        cleaning = _to_bool(rm.get("Cleaning"))
        lock_put = _to_bool(rm.get("Lock Put"))

        unchanged = bool(
            prev
            and prev["type"] == htype
            and prev["cap"] == cap
            and prev["bed"] == bed
            and prev["lock_put"] == lock_put
            and prev["pwd"] == pwd
            and prev["cleaning"] == cleaning
        )
        if return_details:
            statuses.append({"hostel": hostel, "room": room_no, "sync_status": "Synced"})
        if unchanged:
            continue
        changed_params.append((hostel, room_no, htype, cap, bed, lock_put, pwd, cleaning, edited_dt))

    if zero_bed_rooms:
        cur.executemany(
            'UPDATE Rooms SET "Bed" = 0, "config_version" = COALESCE("config_version", 1) + 1, '
            '"sheet_updated_at" = COALESCE(%s, "sheet_updated_at") '
            'WHERE "Hostel Name" = %s AND "Room Number" = %s',
            zero_bed_rooms,
        )
    if changed_params:
        discovered_pairs = {(p[0], p[2]) for p in changed_params if p[0] and p[2] in ("Boys", "Girls")}
        append_new_hostels_to_fill_order(cur, discovered_pairs)
        if edited_dt:
            cur.executemany(
                'INSERT INTO Rooms ("Hostel Name", "Room Number", "Hostel Type", "Capacity", '
                '"Bed", "Lock Put", "Password", "Cleaning", "sheet_updated_at", "config_version") '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1) '
                'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
                '"Hostel Type" = EXCLUDED."Hostel Type", "Capacity" = EXCLUDED."Capacity", '
                '"Bed" = EXCLUDED."Bed", "Lock Put" = EXCLUDED."Lock Put", '
                '"Password" = EXCLUDED."Password", "Cleaning" = EXCLUDED."Cleaning", '
                '"sheet_updated_at" = EXCLUDED."sheet_updated_at", '
                '"config_version" = COALESCE(Rooms."config_version", 1) + 1',
                changed_params,
            )
        else:
            cur.executemany(
                'INSERT INTO Rooms ("Hostel Name", "Room Number", "Hostel Type", "Capacity", '
                '"Bed", "Lock Put", "Password", "Cleaning", "config_version") '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 1) '
                'ON CONFLICT ("Hostel Name", "Room Number") DO UPDATE SET '
                '"Hostel Type" = EXCLUDED."Hostel Type", "Capacity" = EXCLUDED."Capacity", '
                '"Bed" = EXCLUDED."Bed", "Lock Put" = EXCLUDED."Lock Put", '
                '"Password" = EXCLUDED."Password", "Cleaning" = EXCLUDED."Cleaning", '
                '"config_version" = COALESCE(Rooms."config_version", 1) + 1',
                [p[:-1] for p in changed_params],
            )

    total_changed = len({(row[0], row[1]) for row in changed_params}
                        | {(row[1], row[2]) for row in zero_bed_rooms})
    t_end = time.perf_counter()
    log.info(
        "TIMING_SYNC op=upsert_rooms rows=%d changed=%d rooms_ms=%.2f allocs_ms=%.2f write_ms=%.2f",
        len(room_records), total_changed,
        (t_rooms - t0) * 1000, (t_allocs - t_rooms) * 1000, (t_end - t_allocs) * 1000,
    )
    if return_details:
        return total_changed, skipped_older, statuses, errors
    return total_changed, skipped_older


_rooms_val_cond = threading.Condition()
_rooms_val_in_flight = False
_rooms_val_last_result = None


def validate_rooms_from_sheet(get_conn, max_age=3.0, total_timeout=8.0):
    """Fail-closed pre-allotment room validation with single-flight coalescing and bounded wait."""
    global _last_rooms_pull_ts, _rooms_val_in_flight, _rooms_val_last_result
    generation = None
    if dr.enabled():
        s = dr.status(get_conn)
        generation = s["generation"]
        if s["mode"] != "NORMAL":
            return {"ok": s["mode"] == "DATABASE_ONLY" and s["fresh"], "generation": generation,
                    "error": "Live room validation paused. " + s["reason"]}
        if not is_configured():
            return {"ok": False, "error": "Missing Sheets configuration."}
    if not is_configured():
        return {"ok": True, "generation": generation, "synced": False, "reason": "Google Sheets not configured."}
    now = time.monotonic()
    if max_age > 0 and (now - _last_rooms_pull_ts) < max_age:
        return {"ok": True, "generation": generation, "synced": False, "reason": "Rooms data is already fresh."}

    deadline = time.monotonic() + total_timeout

    # Single-flight coalescing: if another request is already validating Rooms, wait for its result
    # instead of failing with 'Sheet sync in progress' or issuing a duplicate Sheets read.
    with _rooms_val_cond:
        if _rooms_val_in_flight:
            while _rooms_val_in_flight:
                left = deadline - time.monotonic()
                if left <= 0:
                    return {"ok": False, "retryable": True, "error": "Room validation timed out; please retry."}
                _rooms_val_cond.wait(left)
            if _rooms_val_last_result is not None and (time.monotonic() - _last_rooms_pull_ts) < max(max_age, 2.0):
                return dict(_rooms_val_last_result)
        _rooms_val_in_flight = True

    result = None
    try:
        with _rooms_pull_lock:
            now = time.monotonic()
            if max_age > 0 and (now - _last_rooms_pull_ts) < max_age:
                result = {"ok": True, "generation": generation, "synced": False, "reason": "Rooms data is already fresh."}
                return result

            last_err = None
            for attempt in range(2):
                if time.monotonic() >= deadline:
                    break
                conn = None
                try:
                    t_v0 = time.perf_counter()
                    conn = get_conn()
                    cur = conn.cursor()
                    pre_ver = _get_sync_state(cur, "rooms_config")
                    conn.rollback()
                    conn.close()
                    conn = None
                    t_pre_db = time.perf_counter()

                    ss = _get_spreadsheet()
                    room_records = read_room_records(ss, use_cache=(attempt == 0))
                    t_sheets = time.perf_counter()

                    conn = get_conn()
                    cur = conn.cursor()
                    cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
                    t_lock = time.perf_counter()
                    curr_ver = _get_sync_state(cur, "rooms_config")
                    if curr_ver != pre_ver:
                        conn.rollback()
                        last_err = "Concurrent room configuration update detected."
                        continue

                    if dr.enabled():
                        dr.authorize(cur, generation, inbound=True)
                        changed, _, _, errors = _upsert_room_records_diff(cur, room_records, return_details=True)
                        dr.verify_rooms(cur, room_records, errors)
                    else:
                        changed, _ = _upsert_room_records_diff(cur, room_records)
                    if changed > 0:
                        _bump_sync_states(cur, "rooms_config", "allotments")
                    conn.commit()
                    t_commit = time.perf_counter()
                    log.info(
                        "TIMING_SYNC op=validate_rooms attempt=%d pre_db_ms=%.2f sheets_ms=%.2f lock_ms=%.2f upsert_commit_ms=%.2f total_ms=%.2f",
                        attempt + 1,
                        (t_pre_db - t_v0) * 1000, (t_sheets - t_pre_db) * 1000,
                        (t_lock - t_sheets) * 1000, (t_commit - t_lock) * 1000, (t_commit - t_v0) * 1000,
                    )
                    _last_rooms_pull_ts = time.monotonic()
                    result = {"ok": True, "generation": generation, "synced": True, "changed": changed}
                    return result
                except Exception as e:
                    last_err = str(e)
                    if dr.enabled() and dr.classification(e):
                        if conn:
                            conn.rollback()
                        dr.failed(get_conn, e, generation)
                        break
                    _invalidate_room_tabs_cache()
                    if conn is not None:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
            result = {
                "ok": False,
                "retryable": True,
                "error": f"Cannot verify live room status with Google Sheets ({last_err or 'timeout'}). Please retry.",
            }
            return result
    finally:
        with _rooms_val_cond:
            _rooms_val_in_flight = False
            _rooms_val_last_result = result
            _rooms_val_cond.notify_all()


_discovery_lock = threading.Lock()
_last_discovery_ts = 0.0
_discovery_receipt = None


def _valid_hostel_pairs(room_records):
    valid_pairs = {
        (
            str(rm.get("Hostel Name", "")).strip(),
            "Girls" if str(rm.get("Hostel Type") or rm.get("Type") or "").strip().lower() in ("girls", "girl", "female", "f")
            else ("Boys" if str(rm.get("Hostel Type") or rm.get("Type") or "").strip().lower() in ("boys", "boy", "male", "m") else ""),
        )
        for rm in room_records
        if _to_int(rm.get("Room Number"), default=-1) >= 0
        and _to_int(str(rm.get("Capacity") or rm.get("Beds") or "").strip(), default=-1) >= 1
    }
    valid_pairs = {(h, t) for h, t in valid_pairs if h and t in ("Boys", "Girls")}
    return valid_pairs


def discover_new_hostels_from_sheet(get_conn, force=False, min_interval=None):
    """Discover newly added/populated hostel tabs without blocking callers unless force=True."""
    global _last_discovery_ts
    if dr.enabled() and dr.status(get_conn)["mode"] != "NORMAL":
        return {"synced": False, "reason": "Inbound Sheets updates suspended."}
    if min_interval is None:
        min_interval = PULL_INTERVAL_SEC
    if not is_configured():
        return {"ok": True, "discovered": []}
    now = time.monotonic()
    if not force and (
        (now - _last_discovery_ts) < min_interval or _discovery_lock.locked() or _pull_in_flight
    ):
        return {"ok": True, "discovered": [], "skipped": "recent"}

    def _run():
        global _last_discovery_ts, _last_rooms_pull_ts, _discovery_receipt
        with _discovery_lock:
            t0 = time.perf_counter()
            if not force and (time.monotonic() - _last_discovery_ts) < min_interval:
                return {"ok": True, "discovered": [], "skipped": "recent"}
            conn = None
            try:
                _discovery_receipt = None
                pre_conn = get_conn()
                try:
                    generation = dr.state(pre_conn.cursor())["generation"] if dr.enabled() else None
                    pre_rooms_version = _get_sync_state(pre_conn.cursor(), "rooms_config")
                finally:
                    pre_conn.close()
                ss = _get_spreadsheet()
                room_records = read_room_records(ss, use_cache=False)
                conn = get_conn()
                cur = conn.cursor()
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
                if dr.enabled():
                    dr.authorize(cur, generation, inbound=True)
                if _get_sync_state(cur, "rooms_config") != pre_rooms_version:
                    conn.rollback()
                    return {"ok": False, "error": "Rooms changed during Sheet discovery. Retry discovery."}
                if not room_records:
                    _last_discovery_ts = time.monotonic()
                    return {"ok": True, "discovered": []}
                cur.execute('SELECT DISTINCT "Hostel Name" FROM Rooms')
                before_hostels = {str(r[0]).strip() for r in cur.fetchall() if r[0]}
                if dr.enabled():
                    changed, _, _, errors = _upsert_room_records_diff(cur, room_records, return_details=True)
                else:
                    changed, _ = _upsert_room_records_diff(cur, room_records)
                sheet_room_keys = {
                    (str(rm.get("Hostel Name", "")).strip(), _to_int(rm.get("Room Number"), default=-1))
                    for rm in room_records
                    if str(rm.get("Hostel Name", "")).strip() and _to_int(rm.get("Room Number"), default=-1) >= 0
                }
                if sheet_room_keys:
                    cur.execute('SELECT "Hostel Name", "Room Number" FROM Rooms')
                    stale_rooms = [
                        (h, r) for h, r in cur.fetchall()
                        if (str(h).strip(), int(r)) not in sheet_room_keys
                    ]
                    if stale_rooms:
                        cur.executemany(
                            'DELETE FROM Rooms WHERE "Hostel Name" = %s AND "Room Number" = %s '
                            'AND NOT EXISTS (SELECT 1 FROM Allocations a '
                            'WHERE a."Hostel Name" = Rooms."Hostel Name" AND a."Room Number" = Rooms."Room Number")',
                            stale_rooms,
                        )
                        changed += len(stale_rooms)
                valid_pairs = _valid_hostel_pairs(room_records)
                added_order = append_new_hostels_to_fill_order(cur, valid_pairs)
                if changed > 0 or added_order:
                    _bump_sync_states(cur, "rooms_config", "allotments")
                if dr.enabled():
                    dr.verify_rooms(cur,room_records,errors)
                committed_version = _get_sync_state(cur, "rooms_config")
                conn.commit()
                _last_discovery_ts = time.monotonic()
                _last_rooms_pull_ts = _last_discovery_ts
                _discovery_receipt = (ss, committed_version, _last_discovery_ts)
                cur_after = sorted({h for h, _ in valid_pairs if h not in before_hostels} | {h for h, _ in added_order})
                log.info(
                    "TIMING_SYNC op=discover_hostels discovered=%s changed=%d total_ms=%.2f",
                    cur_after, changed, (time.perf_counter() - t0) * 1000,
                )
                return {"ok": True, "discovered": cur_after, "changed": changed}
            except Exception as exc:
                log.exception("Hostel worksheet discovery failed")
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                return {"ok": False, "error": str(exc)}
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

    if force:
        return _run()
    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "started": True}


def apply_webhook_rows(cur, tab_name, headers, rows, edited_at_ms=None):
    """Apply incremental Google Apps Script onEdit rows inside caller's hospi_allot transaction."""
    clean_hdr = [str(h).strip() for h in (headers or [])]
    vals = [clean_hdr] + [list(r) for r in (rows or [])]
    recs = _rows_to_records(vals)
    if not recs:
        return {"kind": "noop", "changed": 0}

    if _looks_like_rooms_tab(clean_hdr):
        tname = str(tab_name or "").strip()
        for rec in recs:
            h = str(rec.get("Hostel Name") or rec.get("Hostel") or "").strip()
            if not h and tname.lower() not in ("rooms", "room", "all rooms"):
                rec["Hostel Name"] = tname
        changed, skipped, statuses, errors = _upsert_room_records_diff(
            cur,
            recs,
            edited_at_ms=edited_at_ms,
            return_details=True,
        )
        if changed > 0:
            _invalidate_room_tabs_cache()
            _bump_sync_states(cur, "rooms_config", "allotments")
        return {
            "kind": "rooms",
            "changed": changed,
            "skipped_older": skipped,
            "statuses": statuses,
            "errors": errors,
        }

    if str(tab_name or "").strip().lower() == "registrations":
        if registrations_from_csv(cur):
            return {"kind": "ignored", "changed": 0, "reason": "Registrations are managed by CSV upload."}
        changed = 0
        for r in recs:
            email = str(r.get("Email", "")).strip().lower()
            if not email:
                continue
            pid = registration_key_for_email(cur, email)
            m_cnt = _to_int(r.get("Total Males"))
            f_cnt = _to_int(r.get("Total Females"))
            if m_cnt < 0 or f_cnt < 0:
                continue
            cur.execute(
                'INSERT INTO Registrations ("Payment ID", "Name", "Email", "Team Name", "Phone", '
                '"Total Males", "Total Females", "Ticket Type", "Amount", "Status", "Registered At", "QR Generated") '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) '
                'ON CONFLICT ("Email") DO UPDATE SET '
                '"Name" = EXCLUDED."Name", "Email" = EXCLUDED."Email", "Team Name" = EXCLUDED."Team Name", '
                '"Phone" = EXCLUDED."Phone", "Total Males" = EXCLUDED."Total Males", '
                '"Total Females" = EXCLUDED."Total Females", "Ticket Type" = EXCLUDED."Ticket Type", '
                '"Amount" = EXCLUDED."Amount", "Status" = EXCLUDED."Status", '
                '"Registered At" = EXCLUDED."Registered At"',
                (
                    pid,
                    str(r.get("Name", "")).strip() or pid,
                    str(r.get("Email", "")).strip().lower() or None,
                    str(r.get("Team Name", "")).strip() or None,
                    str(r.get("Phone", "")).strip() or None,
                    m_cnt, f_cnt,
                    str(r.get("Ticket Type", "")).strip() or None,
                    _to_float(r.get("Amount")),
                    str(r.get("Status", "")).strip() or None,
                    str(r.get("Registered At", "")).strip() or None,
                    str(r.get("QR Generated", "")).strip() or None,
                ),
            )
            changed += 1
        if changed > 0:
            _bump_sync_state(cur, "allotments")
        return {"kind": "registrations", "changed": changed}

    return {"kind": "ignored", "changed": 0}


@dr.sheet_writer
def fix_manual_registrations_sheet(get_conn, check_only=False):
    """Copy Registrations into existing Manual sheet with committed allotted rows on top and pending below."""
    if not is_configured():
        raise RuntimeError("Google Sheets env vars (GOOGLE_SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON) are not set.")

    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        allotted_pids = _get_allotted_emails(cur)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    with _sheet_lock:
        ss = _get_spreadsheet()
        ws_reg = ss.worksheet("Registrations")
        try:
            ws_manual = ss.worksheet("Manual")
        except Exception as exc:
            raise RuntimeError("Existing 'Manual' worksheet not found in Master Spreadsheet.") from exc

        if check_only:
            m_vals = ws_manual.get_all_values()
            m_data_rows = sum(1 for r in (m_vals[1:] if len(m_vals) > 1 else []) if any(str(c).strip() for c in r))
            return {
                "ok": True,
                "manual_has_data": m_data_rows > 0,
                "manual_rows": m_data_rows,
                "allotted_count": len(allotted_pids),
            }

        try:
            reg_vals = ws_reg.get_all_values(value_render_option="FORMULA")
        except TypeError:
            reg_vals = ws_reg.get_all_values()
        if not reg_vals:
            return {"ok": True, "total_rows": 0, "allotted_rows": 0, "pending_rows": 0}

        _sync_registrations_green_colors(ss, allotted_pids, force=True)

        header = list(reg_vals[0])
        clean_hdr = [str(h).strip() for h in header]
        if "Email" not in clean_hdr:
            raise RuntimeError("'Registrations' worksheet is missing 'Email' header.")
        pid_col = clean_hdr.index("Email")

        data_rows = [list(r) for r in reg_vals[1:] if any(str(c).strip() for c in r)]
        green_rows = []
        pending_rows = []
        for row in data_rows:
            pid = str(row[pid_col]).strip().lower() if len(row) > pid_col else ""
            if pid and pid in allotted_pids:
                green_rows.append(row)
            else:
                pending_rows.append(row)

        sorted_vals = [header] + green_rows + pending_rows
        ws_manual.clear()
        ws_manual.update("A1", sorted_vals, value_input_option="USER_ENTERED")

        manual_flags = [(i, i <= len(green_rows)) for i in range(1, len(sorted_vals))]
        _apply_row_colors_for_tab(ss, ws_manual, sorted_vals, manual_flags)

        return {
            "ok": True,
            "total_rows": len(data_rows),
            "allotted_rows": len(green_rows),
            "pending_rows": len(pending_rows),
        }


def read_manual_emails():
    """Read non-empty registered emails from the existing Manual worksheet in order."""
    if not is_configured():
        raise RuntimeError("Google Sheets env vars (GOOGLE_SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON) are not set.")
    with _sheet_lock:
        ss = _get_spreadsheet()
        try:
            ws_manual = ss.worksheet("Manual")
        except Exception as exc:
            raise RuntimeError("Existing 'Manual' worksheet not found in Master Spreadsheet.") from exc
        try:
            values = ws_manual.get_all_values(value_render_option="FORMULA")
        except TypeError:
            values = ws_manual.get_all_values()
    if not values:
        return []
    headers = [str(value).strip() for value in values[0]]
    if "Email" not in headers:
        raise RuntimeError("'Manual' worksheet is missing 'Email' header.")
    pid_col = headers.index("Email")
    result, seen = [], set()
    for row in values[1:]:
        pid = str(row[pid_col]).strip().lower() if len(row) > pid_col else ""
        if pid and pid not in seen:
            seen.add(pid)
            result.append(pid)
    return result


def refresh_rooms_from_sheet(get_conn, max_age=2.0, wait_seconds=2.0):
    """Backward-compatible wrapper around validate_rooms_from_sheet."""
    return validate_rooms_from_sheet(get_conn, max_age=max_age, total_timeout=wait_seconds)


def sync_all_to_sheet(conn):
    """Push DB state to Sheets, leaving CSV-managed registrations in PostgreSQL."""
    if not is_configured():
        raise RuntimeError("Google Sheets env vars (GOOGLE_SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON) are not set.")

    cur = conn.cursor()
    with _sheet_lock:
        ss = _get_spreadsheet()

        # 1. Registrations (only when Google Sheets remains their source)
        reg_rows = []
        if not registrations_from_csv(cur):
            cur.execute(
                'SELECT r."Payment ID", r."Name", r."Email", r."Team Name", r."Phone", '
                'r."Total Males", r."Total Females", r."Ticket Type", r."Amount", '
                'r."Status", r."Registered At", r."QR Generated", leader."Email" '
                'FROM Registrations r LEFT JOIN Registrations leader ON leader."Payment ID"=r."Merged Into" '
                'ORDER BY r."Payment ID"'
            )
            reg_rows = [
                [("" if v is None else str(v)) for v in row[1:]]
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
                hrows = by_hostel.get(title, [])
                if not hrows and title.lower() == "hostel 10":
                    hrows = by_hostel.get("H10", [])
                if not hrows:
                    continue
                ws_hostel = _get_or_create_tab(ss, title, ROOM_HEADERS)
                ws_hostel.clear()
                ws_hostel.update(
                    "A1", [ROOM_HEADERS] + hrows,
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
        title = _alloc_tab_title(ss)
        ws_alloc = _get_or_create_tab(ss, title, ALLOC_HEADERS)
        padded = [list(r) + [""] * max(0, len(ALLOC_HEADERS) - len(r)) for r in alloc_rows]
        ws_alloc.clear()
        ws_alloc.update("A1", [ALLOC_HEADERS] + padded, value_input_option="USER_ENTERED")

        # 4. Allotted summary tab (Allotted Rooms)
        allotted_rows = _build_allotted_rows(cur)
        ws_allotted = _get_or_create_tab(ss, ALLOTTED_TAB, ALLOTTED_HEADERS)
        ws_allotted.clear()
        ws_allotted.update("A1", [ALLOTTED_HEADERS] + allotted_rows, value_input_option="USER_ENTERED")

        # 5. Highlight fully booked room rows green (and clear non-full rows)
        _sync_room_full_colors(ss, _compute_full_rooms(cur))

    return {
        "registrations": len(reg_rows),
        "rooms": len(room_rows),
        "allocations": len(alloc_rows),
        "allotted_rooms": len(allotted_rows),
    }


def sync_all_from_sheet(conn, include_allocations=True, room_max_age=0.0):
    """Apply a full snapshot once, including its room discovery work."""
    global _last_discovery_ts, _last_rooms_pull_ts
    if not is_configured():
        raise RuntimeError("Google Sheets env vars (GOOGLE_SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON) are not set.")

    cur_pre = conn.cursor()
    generation = dr.state(cur_pre)["generation"] if dr.enabled() else None
    pre_outbox_seq = _get_sync_state(cur_pre, "outbox_seq")
    pre_rooms_version = _get_sync_state(cur_pre, "rooms_config")
    sheet_registrations = not registrations_from_csv(cur_pre)
    conn.rollback()

    with _sheet_lock:
        ss = _get_spreadsheet()
        # A discovery that won the race already applied the room portion.
        # Recheck its committed version under the allotment lock before proceeding.
        receipt = _discovery_receipt
        rooms_applied = (
            room_max_age > 0 and receipt is not None and receipt[0] is ss
            and receipt[1] == pre_rooms_version
            and time.monotonic() - receipt[2] < room_max_age
        )
        cached_alloc = next((title for title in allocation_tab_names()
                             if _get_cached_ws(ss, title) is not None), None) if rooms_applied else None
        rooms_applied = bool(cached_alloc and (
            not sheet_registrations or _get_cached_ws(ss, "Registrations") is not None
        ))
        if rooms_applied:
            alloc_title = cached_alloc
            room_ws = []
        else:
            all_ws = ss.worksheets()
            for ws in all_ws:
                _set_cached_ws(ss, getattr(ws, "title", ""), ws)
            ws_titles = {str(ws.title).strip(): ws for ws in all_ws}
            if sheet_registrations and "Registrations" not in ws_titles:
                _get_or_create_tab(ss, "Registrations", REG_HEADERS)
            alloc_title = next(
                (t for t in allocation_tab_names() if t in ws_titles), ALLOC_TAB
            )
            if alloc_title not in ws_titles:
                _get_or_create_tab(ss, alloc_title, ALLOC_HEADERS)
            room_ws = _rooms_worksheets(ss, all_ws=all_ws)
            if not room_ws:
                room_ws = [_get_or_create_tab(ss, "Rooms", ROOM_HEADERS)]

        batch_tabs = (["Registrations"] if sheet_registrations else []) + [alloc_title] + [str(ws.title).strip() for ws in room_ws]
        include_summary = dr.enabled() and _get_cached_ws(ss,ALLOTTED_TAB) is not None
        if include_summary:
            batch_tabs.append(ALLOTTED_TAB)
        batch_res = ss.values_batch_get([f"'{t}'!A:Z" for t in batch_tabs])
        vrs = batch_res.get("valueRanges", [])
        if len(vrs) != len(batch_tabs):
            raise RuntimeError("Incomplete full Sheet snapshot.")

        alloc_index = 1 if sheet_registrations else 0
        reg_records = _rows_to_records(vrs[0].get("values", [])) if sheet_registrations and vrs else []
        alloc_records = _rows_to_records(vrs[alloc_index].get("values", [])) if len(vrs) > alloc_index else []
        by_key = {}
        for ws, vr in zip(room_ws, vrs[alloc_index + 1:]):
            tab_name = str(ws.title).strip()
            for row in _rows_to_records(vr.get("values", [])):
                hostel = str(row.get("Hostel Name") or row.get("Hostel") or "").strip()
                if not hostel and tab_name.lower() not in ("rooms", "room", "all rooms"):
                    hostel = tab_name
                room_no = _to_int(row.get("Room Number"), default=-1)
                if not hostel or room_no < 0:
                    continue
                row["Hostel Name"] = hostel
                if dr.enabled() and (hostel,room_no) in by_key:
                    raise ValueError("Duplicate room in Sheet snapshot")
                by_key[(hostel, room_no)] = row
        room_records = list(by_key.values())

    cur = conn.cursor()
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_allot'))")
    if _get_sync_state(cur, "rooms_config") != pre_rooms_version:
        conn.rollback()
        raise RuntimeError("Rooms changed during Sheet download. Retry reconciliation.")
    if dr.enabled():
        dr.authorize(cur, generation, inbound=True)
    sheet_registrations = sheet_registrations and not registrations_from_csv(cur)
    if not sheet_registrations:
        reg_records = []

    # These reads depend on their predecessors. An outer pipeline adds Flush-only
    # fetches through the pooler; executemany() already batches the independent writes.
    # Keep the existing outer transaction/hospi_allot lock until the commit below.
    with conn.transaction():
        # 1. Upsert Registrations (first pass without Merged Into to satisfy FK order)
        reg_params = []
        merges = []
        skipped_invalid = 0
        keys = registration_keys_for_emails(cur, [
            str(r.get(field) or "") for r in reg_records for field in ("Email", "Merged Into")
        ])
        for r in reg_records:
            email = str(r.get("Email", "")).strip().lower()
            if not email:
                continue
            pid = keys[email]
            m_cnt = _to_int(r.get("Total Males"))
            f_cnt = _to_int(r.get("Total Females"))
            if m_cnt < 0 or f_cnt < 0:
                skipped_invalid += 1
                log.warning("Quarantined invalid registration %s with negative counts (%sM, %sF)", pid, m_cnt, f_cnt)
                continue
            amt = _to_float(r.get("Amount"))
            reg_at = str(r.get("Registered At", "")).strip() or None
            merged_into = str(r.get("Merged Into", "")).strip().lower() or None
            if merged_into and merged_into != email:
                merges.append((keys[merged_into], pid))
            reg_params.append((
                pid,
                str(r.get("Name", "")).strip() or pid,
                str(r.get("Email", "")).strip().lower() or None,
                str(r.get("Team Name", "")).strip() or None,
                str(r.get("Phone", "")).strip() or None,
                m_cnt,
                f_cnt,
                str(r.get("Ticket Type", "")).strip() or None,
                amt,
                str(r.get("Status", "")).strip() or None,
                reg_at,
                str(r.get("QR Generated", "")).strip() or None,
            ))
        imported_ids = {row[0] for row in reg_params}
        cur.execute('SELECT "Payment ID" FROM Registrations')
        known_ids = imported_ids | {row[0] for row in cur.fetchall()}
        if any(leader not in known_ids for leader, _ in merges):
            raise ValueError("Merged Into must reference an existing registered email")
        reg_count = len(reg_params)
        if reg_params:
            cur.executemany(
                'INSERT INTO Registrations ("Payment ID", "Name", "Email", "Team Name", "Phone", '
                '"Total Males", "Total Females", "Ticket Type", "Amount", "Status", "Registered At", "QR Generated") '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) '
                'ON CONFLICT ("Email") DO UPDATE SET '
                '"Name" = EXCLUDED."Name", "Email" = EXCLUDED."Email", "Team Name" = EXCLUDED."Team Name", '
                '"Phone" = EXCLUDED."Phone", "Total Males" = EXCLUDED."Total Males", '
                '"Total Females" = EXCLUDED."Total Females", "Ticket Type" = EXCLUDED."Ticket Type", '
                '"Amount" = EXCLUDED."Amount", "Status" = EXCLUDED."Status", '
                '"Registered At" = EXCLUDED."Registered At", "QR Generated" = EXCLUDED."QR Generated"',
                reg_params,
            )

        # Protect DB Registrations ("Merged Into" / "QR Generated") & Allocations when outbox jobs are pending
        pending_alloc_outbox = False
        protected_reg_pids = set()
        try:
            ensure_outbox_table(cur)
            cur.execute(
                "SELECT kind, payload FROM public.sheet_sync_outbox "
                "WHERE status IN ('pending', 'processing', 'failed')"
            )
            for ob_kind, ob_payload in cur.fetchall():
                if ob_kind in ("allocations", "allotted_rooms"):
                    pending_alloc_outbox = True
                elif ob_kind == "registrations" and ob_payload:
                    for p in (json.loads(ob_payload) or []):
                        protected_reg_pids.add(str(p).strip())
        except Exception:
            pass

        # Abort stale allocation/merge reconciliation if outbox changed while reading Sheets
        curr_outbox_seq = _get_sync_state(cur, "outbox_seq")
        outbox_changed_mid_pull = (curr_outbox_seq != pre_outbox_seq)

        # Second pass: apply Merged Into (skip rows with pending registrations outbox updates)
        if not sheet_registrations or outbox_changed_mid_pull:
            pass
        elif not protected_reg_pids and not pending_alloc_outbox:
            cur.execute('UPDATE Registrations SET "Merged Into" = NULL WHERE "Email" IS NOT NULL')
            if merges:
                cur.executemany(
                    'UPDATE Registrations SET "Merged Into" = %s WHERE "Payment ID" = %s',
                    merges,
                )
        elif not pending_alloc_outbox:
            merge_targets = {pid for _, pid in merges}
            cur.execute('SELECT "Payment ID" FROM Registrations WHERE "Merged Into" IS NOT NULL')
            for (pid_row,) in cur.fetchall():
                if pid_row not in protected_reg_pids and pid_row not in merge_targets:
                    cur.execute('UPDATE Registrations SET "Merged Into" = NULL WHERE "Payment ID" = %s', (pid_row,))
            for leader_p, mem_p in merges:
                if mem_p not in protected_reg_pids:
                    cur.execute('UPDATE Registrations SET "Merged Into" = %s WHERE "Payment ID" = %s', (leader_p, mem_p))

        # 2. Upsert Rooms
        # A per-hostel tab may leave out Hostel Type / Capacity; keep the type already
        # known for that room instead of flipping it to Boys.
        sheet_room_keys = {
            (str(rm.get("Hostel Name", "")).strip(), _to_int(rm.get("Room Number"), default=-1))
            for rm in room_records
            if str(rm.get("Hostel Name", "")).strip() and _to_int(rm.get("Room Number"), default=-1) >= 0
        }
        room_count = len(sheet_room_keys)
        stale_rooms = []
        if room_records:
            if dr.enabled():
                rooms_changed, _, _, room_errors = _upsert_room_records_diff(cur, room_records, return_details=True)
            else:
                rooms_changed, _ = _upsert_room_records_diff(cur, room_records)
            cur.execute('SELECT "Hostel Name", "Room Number" FROM Rooms')
            stale_rooms = [
                (h, r) for h, r in cur.fetchall()
                if (str(h).strip(), int(r)) not in sheet_room_keys
            ]
            if stale_rooms:
                cur.executemany(
                    'DELETE FROM Rooms WHERE "Hostel Name" = %s AND "Room Number" = %s '
                    'AND NOT EXISTS (SELECT 1 FROM Allocations a '
                    'WHERE a."Hostel Name" = Rooms."Hostel Name" AND a."Room Number" = Rooms."Room Number")',
                    stale_rooms,
                )
            order_added = append_new_hostels_to_fill_order(cur, _valid_hostel_pairs(room_records))
            if rooms_changed or stale_rooms or order_added:
                _bump_sync_states(cur, "rooms_config", "allotments")

        # 3. Upsert Allocations (skip if outbox has pending DB -> Sheet updates or changed mid-pull)
        alloc_count = 0
        stale_allocs = []
        if include_allocations and not dr.enabled() and not pending_alloc_outbox and not outbox_changed_mid_pull:
            cur.execute('SELECT "Email" FROM Registrations WHERE "Email" IS NOT NULL')
            valid_pids = {r[0] for r in cur.fetchall()}
            cur.execute('SELECT "Hostel Name", "Room Number", "Capacity", "Bed", "Cleaning", "Lock Put" FROM Rooms')
            room_limits = {(str(h).strip(), int(rn)): max(0, min(cap, bed or 0, 5))
                           if clean and locked else 0
                           for h, rn, cap, bed, clean, locked in cur.fetchall()}
            valid_rooms = set(room_limits)
            blocked_allocation_import = False

            alloc_deletes = []
            alloc_upserts = []
            for al in alloc_records:
                hostel = str(al.get("Hostel Name", "")).strip()
                room_no = _to_int(al.get("Room Number"), default=-1)
                if not hostel or room_no < 0:
                    continue
                mems = [str(al.get(f"Mem {i}", "")).strip().lower() or None for i in range(1, 6)]
                if not any(mems):
                    alloc_deletes.append((hostel, room_no))
                elif (hostel, room_no) not in valid_rooms:
                    log.warning("Skipping sheet allocation for unknown room %s %s", hostel, room_no)
                elif sum(bool(m) for m in mems) > room_limits[(hostel, room_no)]:
                    blocked_allocation_import = True
                    log.warning("Skipping sheet allocation for ineligible/over-capacity room %s %s", hostel, room_no)
                elif any(m and m not in valid_pids for m in mems):
                    log.warning("Skipping sheet allocation for %s %s due to unknown registered email", hostel, room_no)
                else:
                    alloc_upserts.append((hostel, room_no, *mems))

            if blocked_allocation_import:
                # An invalid destination must not erase a participant's original room.
                # Keep the entire allocation snapshot unchanged; room metadata still syncs.
                alloc_deletes.clear()
                alloc_upserts.clear()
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
            sheet_alloc_keys = {(a[0], a[1]) for a in alloc_upserts}
            recent_pids = set()
            try:
                cur.execute(
                    "SELECT payment_id, updated_at FROM public.allotment_logs"
                )
                cutoff = time.time() - 30.0
                for lpid, uat in cur.fetchall():
                    if not lpid or not uat:
                        continue
                    try:
                        if hasattr(uat, "timestamp"):
                            ts = uat.timestamp() if uat.tzinfo else uat.replace(tzinfo=__import__("datetime").timezone.utc).timestamp()
                        else:
                            dt_mod = __import__("datetime")
                            s_uat = str(uat).strip().replace(" ", "T")
                            if not (s_uat.endswith("Z") or "+" in s_uat[10:]):
                                s_uat += "Z"
                            ts = dt_mod.datetime.fromisoformat(s_uat.replace("Z", "+00:00")).timestamp()
                        if ts >= cutoff:
                            recent_pids.add(str(lpid).strip())
                    except Exception:
                        pass
            except Exception:
                pass

            cur.execute(
                'SELECT "Hostel Name", "Room Number", "Mem 1", "Mem 2", "Mem 3", "Mem 4", "Mem 5" FROM Allocations'
            )
            cur_rows = cur.fetchall()
            cur.execute('SELECT "Email", "Payment ID" FROM Registrations WHERE "Email" IS NOT NULL')
            email_ids = dict(cur.fetchall())
            stale_allocs = [
                (row[0], row[1]) for row in cur_rows
                if not blocked_allocation_import
                and (str(row[0]).strip(), int(row[1])) not in sheet_alloc_keys
                and not any(m and email_ids.get(str(m).strip()) in recent_pids for m in row[2:])
            ]
            if stale_allocs:
                cur.executemany(
                    'DELETE FROM Allocations WHERE "Hostel Name" = %s AND "Room Number" = %s',
                    stale_allocs,
                )
            if sheet_room_keys and stale_rooms:
                cur.executemany(
                    'DELETE FROM Rooms WHERE "Hostel Name" = %s AND "Room Number" = %s '
                    'AND NOT EXISTS (SELECT 1 FROM Allocations a '
                    'WHERE a."Hostel Name" = Rooms."Hostel Name" AND a."Room Number" = Rooms."Room Number")',
                    stale_rooms,
                )

    # Only bump allotments ETag when actual allocations/merges/stale changes occurred
    if alloc_count > 0 or stale_allocs or (not outbox_changed_mid_pull and merges):
        _bump_sync_state(cur, "allotments")
    if dr.enabled() and not rooms_applied:
        dr.verify_rooms(cur,room_records,room_errors if room_records else [])
    if dr.enabled() and not pending_alloc_outbox and not outbox_changed_mid_pull:
        cur.execute('SELECT "Hostel Name","Room Number","Mem 1","Mem 2","Mem 3","Mem 4","Mem 5" FROM Allocations')
        db_image = dr.allocation_image(_normalized_allocation_map(cur.fetchall()))
        sheet_image = dr.allocation_image(_normalized_allocation_map(alloc_records))
        if db_image == sheet_image:
            dr.save(cur, "allocations", db_image)
            if include_summary:
                observed = summary_image(vrs[-1].get("values",[])[1:])
                if observed == summary_image(_build_allotted_rows(cur)):
                    dr.save(cur,"summary",observed)
                    cur.execute("UPDATE dr_control SET last_sync=clock_timestamp() WHERE singleton")
        if sheet_registrations and not protected_reg_pids:
            dr.save(cur, "registrations", registration_image(reg_records))
            dr.save(cur, "registration_inputs", registration_input_digest(reg_records))
    conn.commit()
    if not rooms_applied:
        _last_discovery_ts = time.monotonic()
        _last_rooms_pull_ts = _last_discovery_ts
    return {
        "registrations": reg_count,
        "skipped_invalid": skipped_invalid,
        "rooms": room_count,
        "allocations": alloc_count,
    }
