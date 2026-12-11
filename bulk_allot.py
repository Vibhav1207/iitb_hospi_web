"""Durable administrator-driven bulk allocation worker."""

import logging
import threading
import time
import uuid
from contextvars import ContextVar


log = logging.getLogger(__name__)
_lock = threading.Lock()
_running = False
_in_bulk_item = ContextVar("bulk_allot_item", default=False)


def item_context():
    return _in_bulk_item.set(True)


def reset_item_context(token):
    _in_bulk_item.reset(token)


def in_item_context():
    return _in_bulk_item.get()


def _worker_loop(get_conn, allocate_one):
    global _running
    try:
        while True:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("""
                    SELECT id, mode, notifications FROM public.bulk_allot_jobs
                    WHERE status IN ('queued','running')
                    ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED
                """)
                job = cur.fetchone()
                if not job:
                    return
                job_id, mode, notifications = job
                cur.execute("UPDATE public.bulk_allot_jobs SET status='running', started_at=COALESCE(started_at,NOW()), updated_at=NOW() WHERE id=%s", (job_id,))
                cur.execute("""
                    SELECT payment_id FROM public.bulk_allot_items
                    WHERE job_id=%s AND status='pending' ORDER BY ordinal LIMIT 1 FOR UPDATE SKIP LOCKED
                """, (job_id,))
                item = cur.fetchone()
                if not item:
                    cur.execute("UPDATE public.bulk_allot_jobs SET status='completed', finished_at=NOW(), updated_at=NOW() WHERE id=%s", (job_id,))
                    continue
                payment_id = item[0]
            try:
                result = allocate_one(get_conn, payment_id, mode, notifications)
            except Exception as exc:
                # Leave the item pending: a crash can occur after the
                # allocation transaction commits but before progress is saved.
                # The allocator's existing-allocation check makes retry safe.
                result = {"status": "pending", "error": type(exc).__name__}
                log.exception("Bulk allocation item failed job=%s", job_id)
            with get_conn() as conn, conn.cursor() as cur:
                status = result.get("status", "failed")
                cur.execute("""
                    UPDATE public.bulk_allot_items
                    SET status=%s, participants=%s, history_id=%s, error=%s, updated_at=NOW()
                    WHERE job_id=%s AND payment_id=%s AND status='pending'
                """, (status, int(result.get("participants", 0)), result.get("history_id"), result.get("error"), job_id, payment_id))
                cur.execute("""
                    UPDATE public.bulk_allot_jobs SET
                      processed_groups=processed_groups+CASE WHEN %s='pending' THEN 0 ELSE 1 END,
                      allocated_groups=allocated_groups+CASE WHEN %s='allocated' THEN 1 ELSE 0 END,
                      allocated_participants=allocated_participants+%s,
                      capacity_groups=capacity_groups+CASE WHEN %s='capacity' THEN 1 ELSE 0 END,
                      invalid_groups=invalid_groups+CASE WHEN %s='invalid' THEN 1 ELSE 0 END,
                      updated_at=NOW(),
                      status=CASE WHEN %s='pending' THEN 'paused' ELSE status END,
                      last_error=CASE WHEN %s='pending' THEN %s ELSE last_error END
                    WHERE id=%s
                """, (status, status, int(result.get("participants", 0)), status, status,
                      status, status, result.get("error"), job_id))
            # No fixed sleep: each item already uses bounded transactions and
            # the worker must drain a large backlog without starving progress.
    finally:
        with _lock:
            _running = False


def start(get_conn, allocate_one):
    global _running
    with _lock:
        if _running:
            return False
        _running = True
        def runner():
            global _running
            while True:
                try:
                    _worker_loop(get_conn, allocate_one)
                    with _lock:
                        _running = False
                    return
                except Exception:
                    log.exception("Bulk allot worker unavailable; retrying")
                    time.sleep(5)
        threading.Thread(target=runner, name="bulk-allot-worker", daemon=True).start()
        return True


def create_job(cur, mode, notifications, actor, payment_ids):
    job_id = uuid.uuid4()
    request_id = uuid.uuid4().hex
    cur.execute("""
        INSERT INTO public.bulk_allot_jobs(id,request_id,mode,notifications,status,total_groups,actor)
        VALUES (%s,%s,%s,%s,'queued',%s,%s) RETURNING id,request_id
    """, (job_id, request_id, mode, notifications, len(payment_ids), actor))
    job = cur.fetchone()
    cur.executemany("""
        INSERT INTO public.bulk_allot_items(job_id,ordinal,payment_id)
        VALUES (%s,%s,%s) ON CONFLICT (job_id,payment_id) DO NOTHING
    """, [(job_id, i, pid) for i, pid in enumerate(payment_ids)])
    return job
