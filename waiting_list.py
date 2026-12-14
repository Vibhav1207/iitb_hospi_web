"""Persistent PostgreSQL priority waiting list and automatic FIFO clearance worker."""

import hashlib
import json
import logging
import os
import threading
import time

from allocator import plan_gender_partial

log = logging.getLogger(__name__)

_worker_lock = threading.Lock()
_worker_started = False
_wake_event = threading.Event()
_ctx = {}


def ensure_waiting_list_schema(cur):
    """Idempotently ensure the waiting_list table and indexes exist."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS public.waiting_list (
            payment_id TEXT PRIMARY KEY,
            leader_email TEXT NOT NULL DEFAULT '',
            leader_name TEXT NOT NULL DEFAULT '',
            team_name TEXT,
            phone TEXT,
            original_males INTEGER NOT NULL CHECK (original_males >= 0),
            original_females INTEGER NOT NULL CHECK (original_females >= 0),
            allotted_males INTEGER NOT NULL DEFAULT 0 CHECK (allotted_males >= 0),
            allotted_females INTEGER NOT NULL DEFAULT 0 CHECK (allotted_females >= 0),
            remaining_males INTEGER NOT NULL DEFAULT 0 CHECK (remaining_males >= 0),
            remaining_females INTEGER NOT NULL DEFAULT 0 CHECK (remaining_females >= 0),
            status TEXT NOT NULL DEFAULT 'WAITING'
                CHECK (status IN ('WAITING', 'PARTIALLY_ALLOTTED', 'FULLY_ALLOTTED')),
            queue_seq BIGINT GENERATED ALWAYS AS IDENTITY,
            queue_priority INTEGER NOT NULL DEFAULT 100,
            source_counter_id INTEGER,
            source_request_id TEXT,
            note TEXT,
            merged_pids_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            allocations_count INTEGER NOT NULL DEFAULT 0 CHECK (allocations_count >= 0),
            last_email_signature TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at TIMESTAMPTZ,
            CONSTRAINT waiting_list_counts_consistent CHECK (
                allotted_males + remaining_males = original_males
                AND allotted_females + remaining_females = original_females
            )
        )
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_waiting_list_active_fifo "
        "ON public.waiting_list (queue_priority, queue_seq, created_at) "
        "WHERE (remaining_males > 0 OR remaining_females > 0)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_waiting_list_email "
        "ON public.waiting_list (LOWER(BTRIM(leader_email)))"
    )


def has_active_waiting(cur):
    """Return True if any waiting entry still has pending boys or girls."""
    ensure_waiting_list_schema(cur)
    cur.execute(
        "SELECT EXISTS ("
        "SELECT 1 FROM public.waiting_list "
        "WHERE remaining_males > 0 OR remaining_females > 0"
        ")"
    )
    row = cur.fetchone()
    return bool(row and row[0])


def active_waiting_summary(cur):
    """Return aggregate waiting counts and global pause state."""
    ensure_waiting_list_schema(cur)
    cur.execute(
        "SELECT "
        "COALESCE(SUM(remaining_males), 0), "
        "COALESCE(SUM(remaining_females), 0), "
        "COUNT(*) "
        "FROM public.waiting_list "
        "WHERE remaining_males > 0 OR remaining_females > 0"
    )
    row = cur.fetchone() or (0, 0, 0)
    boys = int(row[0] or 0)
    girls = int(row[1] or 0)
    groups = int(row[2] or 0)
    return {
        "boys_waiting": boys,
        "girls_waiting": girls,
        "total_waiting": boys + girls,
        "waiting_groups": groups,
        "paused": groups > 0,
    }


def _row_to_entry(row):
    if not row:
        return None
    return {
        "payment_id": row[0],
        "leader_email": row[1],
        "leader_name": row[2],
        "team_name": row[3],
        "phone": row[4],
        "original_males": int(row[5] or 0),
        "original_females": int(row[6] or 0),
        "allotted_males": int(row[7] or 0),
        "allotted_females": int(row[8] or 0),
        "remaining_males": int(row[9] or 0),
        "remaining_females": int(row[10] or 0),
        "status": row[11],
        "queue_seq": int(row[12] or 0),
        "queue_priority": int(row[13] or 100),
        "source_counter_id": row[14],
        "source_request_id": row[15],
        "note": row[16],
        "merged_pids": row[17] if isinstance(row[17], list) else (json.loads(row[17]) if row[17] else []),
        "allocations_count": int(row[18] or 0),
        "last_email_signature": row[19],
        "created_at": row[20].isoformat() if hasattr(row[20], "isoformat") else row[20],
        "updated_at": row[21].isoformat() if hasattr(row[21], "isoformat") else row[21],
        "completed_at": row[22].isoformat() if hasattr(row[22], "isoformat") else row[22],
    }


_ENTRY_COLS = (
    "payment_id, leader_email, leader_name, team_name, phone, "
    "original_males, original_females, allotted_males, allotted_females, "
    "remaining_males, remaining_females, status, queue_seq, queue_priority, "
    "source_counter_id, source_request_id, note, merged_pids_json, "
    "allocations_count, last_email_signature, created_at, updated_at, completed_at"
)


def get_waiting_entry(cur, payment_id):
    """Return the waiting_list dict for a leader Payment ID, or None."""
    ensure_waiting_list_schema(cur)
    cur.execute(f"SELECT {_ENTRY_COLS} FROM public.waiting_list WHERE payment_id = %s", (payment_id,))
    return _row_to_entry(cur.fetchone())


def list_waiting_entries(cur, include_completed=False, rooms_fn=None):
    """Return ordered waiting entries with optional current room details."""
    ensure_waiting_list_schema(cur)
    where = "" if include_completed else "WHERE remaining_males > 0 OR remaining_females > 0 "
    cur.execute(
        f"SELECT {_ENTRY_COLS} FROM public.waiting_list "
        f"{where}ORDER BY queue_priority ASC, queue_seq ASC, created_at ASC"
    )
    entries = [_row_to_entry(r) for r in cur.fetchall()]
    if rooms_fn is not None:
        for e in entries:
            e["rooms"] = rooms_fn(cur, e["payment_id"])
    return entries


def count_allotted_by_gender(rooms):
    """Return (boys_count, girls_count) actually committed in `rooms`."""
    boys, girls = 0, 0
    for r in rooms or []:
        cnt = int(r.get("mine") or 0)
        t = str(r.get("type") or "").strip().lower()
        if t in ("girls", "female", "f"):
            girls += cnt
        else:
            boys += cnt
    return boys, girls


def compute_status(allotted_m, allotted_f, rem_m, rem_f):
    if rem_m <= 0 and rem_f <= 0:
        return "FULLY_ALLOTTED"
    if allotted_m > 0 or allotted_f > 0:
        return "PARTIALLY_ALLOTTED"
    return "WAITING"


def state_signature(booking, rooms, wait_entry=None):
    """Deterministic digest of a booking's allocation + waiting progress for email dedup."""
    room_parts = sorted(
        (
            str(r.get("hostel") or ""),
            str(r.get("room") or ""),
            str(r.get("type") or ""),
            int(r.get("mine") or 0),
            str(r.get("password") or ""),
        )
        for r in (rooms or [])
    )
    payload = {
        "pid": booking.get("payment_id"),
        "om": int(booking.get("males") or 0),
        "of": int(booking.get("females") or 0),
        "wm": int((wait_entry or {}).get("remaining_males") or 0),
        "wf": int((wait_entry or {}).get("remaining_females") or 0),
        "st": (wait_entry or {}).get("status") or "FULLY_ALLOTTED",
        "rooms": room_parts,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def upsert_waiting_entry(
    cur,
    booking,
    allotted_males,
    allotted_females,
    counter_id=None,
    request_id=None,
    note=None,
    queue_priority=100,
):
    """Insert or update a waiting_list row idempotently inside the active transaction."""
    ensure_waiting_list_schema(cur)
    pid = booking["payment_id"]
    orig_m = max(0, int(booking.get("males") or 0))
    orig_f = max(0, int(booking.get("females") or 0))
    allot_m = max(0, min(orig_m, int(allotted_males or 0)))
    allot_f = max(0, min(orig_f, int(allotted_females or 0)))
    rem_m = max(0, orig_m - allot_m)
    rem_f = max(0, orig_f - allot_f)
    status = compute_status(allot_m, allot_f, rem_m, rem_f)
    merged_snapshot = [
        {
            "payment_id": m.get("payment_id"),
            "name": m.get("name"),
            "males": int(m.get("males") or 0),
            "females": int(m.get("females") or 0),
        }
        for m in (booking.get("merged_members") or [])
    ]
    alloc_inc = 1 if (allot_m > 0 or allot_f > 0) else 0
    cur.execute(
        """
        INSERT INTO public.waiting_list (
            payment_id, leader_email, leader_name, team_name, phone,
            original_males, original_females, allotted_males, allotted_females,
            remaining_males, remaining_females, status, queue_priority,
            source_counter_id, source_request_id, note, merged_pids_json,
            allocations_count, completed_at
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s::jsonb,
            %s, CASE WHEN %s = 'FULLY_ALLOTTED' THEN NOW() ELSE NULL END
        )
        ON CONFLICT (payment_id) DO UPDATE SET
            leader_email = EXCLUDED.leader_email,
            leader_name = EXCLUDED.leader_name,
            team_name = EXCLUDED.team_name,
            phone = EXCLUDED.phone,
            original_males = EXCLUDED.original_males,
            original_females = EXCLUDED.original_females,
            allotted_males = EXCLUDED.allotted_males,
            allotted_females = EXCLUDED.allotted_females,
            remaining_males = EXCLUDED.remaining_males,
            remaining_females = EXCLUDED.remaining_females,
            status = EXCLUDED.status,
            note = COALESCE(EXCLUDED.note, public.waiting_list.note),
            merged_pids_json = EXCLUDED.merged_pids_json,
            allocations_count = public.waiting_list.allocations_count + %s,
            updated_at = NOW(),
            completed_at = CASE WHEN EXCLUDED.status = 'FULLY_ALLOTTED' THEN COALESCE(public.waiting_list.completed_at, NOW()) ELSE NULL END
        RETURNING """ + _ENTRY_COLS,
        (
            pid,
            str(booking.get("email") or "").strip(),
            str(booking.get("name") or "").strip(),
            booking.get("team"),
            booking.get("phone"),
            orig_m,
            orig_f,
            allot_m,
            allot_f,
            rem_m,
            rem_f,
            status,
            int(queue_priority or 100),
            counter_id,
            request_id,
            note,
            json.dumps(merged_snapshot),
            alloc_inc,
            status,
            alloc_inc,
        ),
    )
    return _row_to_entry(cur.fetchone())


def mark_email_signature(cur, payment_id, signature):
    cur.execute(
        "UPDATE public.waiting_list SET last_email_signature = %s, updated_at = NOW() WHERE payment_id = %s",
        (signature, payment_id),
    )


def register_runtime_hooks(
    get_conn,
    lock_fn,
    find_booking_fn,
    load_rooms_fn,
    rooms_of_fn,
    write_group_plan_fn,
    upsert_log_fn,
    bump_version_fn,
    enqueue_email_fn,
    sheets_sync_mod,
    sync_display_fn=None,
    resume_bulk_fn=None,
):
    """Register backend callbacks used by the waiting-list processor and worker."""
    _ctx.clear()
    _ctx.update({
        "get_conn": get_conn,
        "lock_fn": lock_fn,
        "find_booking_fn": find_booking_fn,
        "load_rooms_fn": load_rooms_fn,
        "rooms_of_fn": rooms_of_fn,
        "write_group_plan_fn": write_group_plan_fn,
        "upsert_log_fn": upsert_log_fn,
        "bump_version_fn": bump_version_fn,
        "enqueue_email_fn": enqueue_email_fn,
        "sheets_sync": sheets_sync_mod,
        "sync_display_fn": sync_display_fn,
        "resume_bulk_fn": resume_bulk_fn,
    })


def process_waiting_list(trigger="auto"):
    """
    Process pending waiting_list entries in FIFO order under hospi_allot lock.

    Safe to call from any thread or webhook follow-up: acquires PostgreSQL
    hospi_allot advisory lock, never performs external network calls while
    holding the lock, and wakes outbox/email workers only after commit.
    """
    if not _ctx.get("get_conn"):
        return {"ok": False, "reason": "waiting_list_uninitialized"}

    get_conn = _ctx["get_conn"]
    # Verify room inventory freshness BEFORE opening the transaction or acquiring hospi_allot.
    sheets_sync = _ctx.get("sheets_sync")
    if sheets_sync and sheets_sync.is_configured():
        val_res = sheets_sync.validate_rooms_from_sheet(get_conn, max_age=15.0, total_timeout=5.0)
        if not val_res.get("ok", True):
            return {"ok": False, "deferred": True, "reason": val_res.get("error") or "room_inventory_unverified"}

    conn = None
    processed_groups = 0
    newly_allotted_beds = 0
    completed_groups = 0
    woke_sheets = False
    try:
        conn = get_conn()
        cur = conn.cursor()
        ensure_waiting_list_schema(cur)

        # Fast check before taking global lock when nothing is waiting.
        if not has_active_waiting(cur):
            conn.commit()
            return {"ok": True, "processed": 0, "allotted_beds": 0, "completed": 0, "paused": False}

        batch_limit = max(1, min(100, int(os.environ.get("WAITING_LIST_BATCH_SIZE", "25") or "25")))
        _ctx["lock_fn"](cur)
        cur.execute(
            f"SELECT {_ENTRY_COLS} FROM public.waiting_list "
            "WHERE remaining_males > 0 OR remaining_females > 0 "
            "ORDER BY queue_priority ASC, queue_seq ASC, created_at ASC "
            "LIMIT %s FOR UPDATE",
            (batch_limit,),
        )
        rows = cur.fetchall()
        if not rows:
            conn.commit()
            return {"ok": True, "processed": 0, "allotted_beds": 0, "completed": 0, "paused": False}

        boys_rooms = _ctx["load_rooms_fn"](cur, "Boys")
        girls_rooms = _ctx["load_rooms_fn"](cur, "Girls")
        avail_by_gender = {"Boys": boys_rooms, "Girls": girls_rooms}
        any_sheets_change = False
        completed_pids = []

        for row in rows:
            entry = _row_to_entry(row)
            pid = entry["payment_id"]
            booking = _ctx["find_booking_fn"](cur, pid)
            if not booking:
                continue

            orig_m = max(0, int(booking.get("males") or 0))
            orig_f = max(0, int(booking.get("females") or 0))
            current_rooms = _ctx["rooms_of_fn"](cur, pid)
            cur_m, cur_f = count_allotted_by_gender(current_rooms)
            rem_m = max(0, orig_m - cur_m)
            rem_f = max(0, orig_f - cur_f)

            added_m = 0
            added_f = 0
            plans = []
            for gender, rem in (("Boys", rem_m), ("Girls", rem_f)):
                if rem <= 0:
                    continue
                plan, feasible = plan_gender_partial(avail_by_gender[gender], rem)
                if plan and feasible > 0:
                    plans.append((gender, plan, feasible))
                    if gender == "Boys":
                        added_m = feasible
                    else:
                        added_f = feasible

            if not plans:
                # Still ensure waiting_list counts match committed DB state if needed
                if (
                    entry["allotted_males"] != cur_m
                    or entry["allotted_females"] != cur_f
                    or entry["remaining_males"] != rem_m
                    or entry["remaining_females"] != rem_f
                ):
                    upsert_waiting_entry(cur, booking, cur_m, cur_f, note=entry.get("note"))
                    any_sheets_change = True
                continue

            for gender, plan, _ in plans:
                _ctx["write_group_plan_fn"](cur, plan, booking, gender)

            updated_rooms = _ctx["rooms_of_fn"](cur, pid)
            new_m, new_f = count_allotted_by_gender(updated_rooms)
            new_rem_m = max(0, orig_m - new_m)
            new_rem_f = max(0, orig_f - new_f)
            updated_entry = upsert_waiting_entry(
                cur,
                booking,
                new_m,
                new_f,
                counter_id=entry.get("source_counter_id"),
                request_id=entry.get("source_request_id"),
                note=entry.get("note"),
                queue_priority=entry.get("queue_priority") or 100,
            )

            history_id = _ctx["upsert_log_fn"](
                cur,
                booking,
                updated_rooms,
                note=entry.get("note") or f"Auto waiting-list allotment ({trigger})",
                action="waitlist_complete" if updated_entry["status"] == "FULLY_ALLOTTED" else "waitlist_partial",
            )
            sig = state_signature(booking, updated_rooms, updated_entry)
            if sig != entry.get("last_email_signature"):
                if _ctx["enqueue_email_fn"](cur, booking, updated_rooms, history_id, waiting=updated_entry, state_sig=sig):
                    mark_email_signature(cur, pid, sig)

            if _ctx.get("sync_display_fn") and entry.get("source_counter_id"):
                _ctx["sync_display_fn"](
                    cur,
                    entry.get("source_counter_id"),
                    pid,
                    entry.get("source_request_id"),
                    booking,
                    updated_rooms,
                    updated_entry,
                )

            processed_groups += 1
            newly_allotted_beds += added_m + added_f
            any_sheets_change = True
            if updated_entry["status"] == "FULLY_ALLOTTED":
                completed_groups += 1
                completed_pids.append(pid)
                for m in booking.get("merged_members") or []:
                    if m.get("payment_id"):
                        completed_pids.append(m["payment_id"])

        if any_sheets_change:
            _ctx["bump_version_fn"](cur)
            sheets_sync = _ctx.get("sheets_sync")
            if sheets_sync and sheets_sync.is_configured():
                jobs = [("allocations", None), ("allotted_rooms", None)]
                if completed_pids:
                    jobs.append(("registrations", completed_pids))
                sheets_sync.enqueue_outbox_batch(cur, jobs)
                woke_sheets = True

        summary = active_waiting_summary(cur)
        resumed_bulk = False
        if not summary["paused"]:
            cur.execute("SELECT to_regclass('public.bulk_allot_jobs')")
            has_bulk = cur.fetchone()
            if has_bulk and has_bulk[0]:
                cur.execute(
                    "UPDATE public.bulk_allot_jobs "
                    "SET status='queued', last_error=NULL, updated_at=NOW() "
                    "WHERE status='paused' AND last_error='waiting_list_active' "
                    "RETURNING id"
                )
                resumed_bulk = bool(cur.fetchall())
        conn.commit()
        if woke_sheets and _ctx.get("sheets_sync"):
            _ctx["sheets_sync"].wake_outbox_worker(get_conn)
        if resumed_bulk and _ctx.get("resume_bulk_fn"):
            _ctx["resume_bulk_fn"]()
        if len(rows) >= batch_limit and newly_allotted_beds > 0 and summary["paused"]:
            wake_processor()
        return {
            "ok": True,
            "processed": processed_groups,
            "allotted_beds": newly_allotted_beds,
            "completed": completed_groups,
            **summary,
        }
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        log.exception("process_waiting_list(%s) failed", trigger)
        return {"ok": False, "error": "waiting_list_processing_failed"}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def wake_processor():
    """Wake the background waiting-list clearance worker immediately."""
    _wake_event.set()


def start_waiting_worker(interval_sec=15.0):
    """Start the idempotent background waiting-list worker (startup recovery + event-driven)."""
    global _worker_started
    if os.environ.get("WAITING_LIST_WORKER", "embedded").strip().lower() == "disabled":
        return
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True

    def _loop():
        # Initial startup recovery pass after brief settle delay.
        time.sleep(1.5)
        try:
            process_waiting_list(trigger="startup")
        except Exception:
            log.exception("Startup waiting-list recovery pass failed")
        while True:
            _wake_event.wait(timeout=interval_sec)
            _wake_event.clear()
            try:
                process_waiting_list(trigger="worker")
            except Exception:
                log.exception("Background waiting-list pass failed")

    t = threading.Thread(target=_loop, name="waiting-list-worker", daemon=True)
    t.start()
