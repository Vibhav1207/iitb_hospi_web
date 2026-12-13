"""Durable, asynchronous SMTP notices for newly allotted bookings."""

import html
import logging
import math
import os
import re
import smtplib
import ssl
import threading
import time
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formataddr


log = logging.getLogger(__name__)
_worker_lock = threading.Lock()
_worker_running = False
MAX_ATTEMPTS = 8


def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _sender():
    return os.environ.get("SMTP_FROM_EMAIL", os.environ.get("ALLOCATION_EMAIL_FROM", "")).strip()


def configured():
    return _flag("SMTP_ENABLED") and not _flag("LOAD_TEST_MODE") and bool(
        os.environ.get("SMTP_HOST") and _sender())


def valid_recipient(value):
    return bool(re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", str(value or "")))


def _html(body):
    # Escape every participant-controlled value; no remote assets or tracking.
    paragraphs = "".join("<p style='margin:0 0 16px;white-space:pre-wrap'>" +
                         html.escape(part) + "</p>" for part in body.split("\n\n"))
    return ("<!doctype html><html><head><meta name='viewport' content='width=device-width, initial-scale=1'>"
            "</head><body style='margin:0;background:#edf2f7;font-family:Arial,sans-serif;color:#17243b'>"
            "<main style='max-width:600px;margin:24px auto;background:white;border-radius:12px;overflow:hidden'>"
            "<header style='background:#102b55;color:white;padding:24px'><strong style='font-size:26px'>"
            "TECHFEST</strong><br>IIT Bombay | Hospitality</header>"
            "<section style='padding:24px;line-height:1.6;overflow-wrap:anywhere'>" + paragraphs +
            "</section></main></body></html>")


def _one_line(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _message(booking, rooms):
    leader = _one_line(booking.get("name")) or "Team lead"
    group = _one_line(booking.get("team")) or leader
    lines = [
        f"Hello {leader},", "", "Your Techfest hospitality rooms have been allotted.", "",
        f"Booking: {group}", f"Payment ID: {booking['payment_id']}",
        f"Group: {int(booking.get('males') or 0)} boys, {int(booking.get('females') or 0)} girls",
        "", "Rooms:",
    ]
    for room in rooms:
        beds = int(room.get("mine") or 0)
        lines.append(f"- {_one_line(room['hostel'])}, room {room['room']} ({beds} {'bed' if beds == 1 else 'beds'})")
    lines += ["", "Room access: present your Payment ID and photo ID at the hospitality desk. "
              "Collect room access instructions from the desk before proceeding to your hostel.",
              "Please keep this email for check-in. Do not share room access credentials.", "",
              "Hospitality contact: " + _one_line(os.environ.get(
                  "HOSPITALITY_CONTACT", "Techfest Hospitality desk, IIT Bombay")),
              "", "Techfest Hospitality | IIT Bombay"]
    return f"Techfest hospitality room allotment — {group}", "\n".join(lines) + "\n"


def eligible(booking):
    recipient = str(booking.get("email") or "").strip()
    return configured() and valid_recipient(recipient)


@contextmanager
def _bounded_savepoint(cur):
    # psycopg creates a savepoint inside the already active allotment transaction.
    # SET LOCAL rolls back on failure. Restore the caller's timeouts on success.
    with cur.connection.transaction():
        cur.execute("SELECT current_setting('statement_timeout'), current_setting('lock_timeout')")
        statement, lock = cur.fetchone()
        cur.execute("SET LOCAL statement_timeout = '250ms'")
        cur.execute("SET LOCAL lock_timeout = '50ms'")
        yield
        cur.execute("SELECT set_config('statement_timeout', %s, true), "
                    "set_config('lock_timeout', %s, true)", (statement, lock))


def enqueue_safely(cur, booking, rooms, history_id):
    if not configured():
        return
    if not eligible(booking):
        log.warning("Allocation email skipped event=%s invalid recipient", history_id)
        return
    try:
        with _bounded_savepoint(cur):
            enqueue(cur, booking, rooms, history_id)
    except Exception as exc:
        # Only failures need a marker. Keep operational state out of the audit
        # trail and do not depend on the failed outbox for recovery.
        try:
            with _bounded_savepoint(cur):
                cur.execute("INSERT INTO public.app_settings (key,value) VALUES (%s,%s) "
                            "ON CONFLICT (key) DO NOTHING",
                            (f"allocation_email_due:{history_id}", booking["payment_id"]))
        except Exception as marker_error:
            log.critical("Allocation email intent unavailable event=%s queue_error=%s marker_error=%s",
                         history_id, type(exc).__name__, type(marker_error).__name__)
        else:
            log.error("Allocation email enqueue recovery pending event=%s error=%s",
                      history_id, type(exc).__name__)


def enqueue(cur, booking, rooms, history_id):
    if not eligible(booking):
        return False
    recipient = booking["email"].strip()
    subject, body = _message(booking, rooms)
    cur.execute(
        "INSERT INTO public.allocation_email_outbox "
        "(event_key, payment_id, recipient, subject, body) VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT (event_key) DO NOTHING",
        (f"allocation:{history_id}", booking["payment_id"], recipient, subject, body),
    )
    return True


def statuses(cur, roots):
    result = {}
    try:
        with _bounded_savepoint(cur):
            cur.execute("""
                SELECT DISTINCT ON (h.payment_id) h.payment_id, h.id, m.key IS NOT NULL
                FROM public.allotment_history h LEFT JOIN public.app_settings m
                  ON m.key='allocation_email_due:' || h.id AND m.value=h.payment_id
                WHERE h.payment_id = ANY(%s) ORDER BY h.payment_id, h.id DESC
            """, (roots,))
            latest = {}
            for pid, i, due in cur.fetchall():
                latest[f"allocation:{i}"] = pid
                if due:
                    result[pid] = "recovery"
        with _bounded_savepoint(cur):
            cur.execute("SELECT event_key, status, last_error='superseded' "
                        "FROM public.allocation_email_outbox WHERE event_key = ANY(%s)",
                        (list(latest),))
            for key, status, stale in cur.fetchall():
                result[latest[key]] = "superseded" if stale else status
    except Exception as exc:
        log.error("Allocation email status unavailable error=%s", type(exc).__name__)
    return result


def _recovery_snapshot(cur, pid):
    # One committed snapshot of the final lead, merged registrations and their
    # occupied beds. Never import the Flask app or initialize a Sheets client.
    cur.execute("""
        WITH members AS (
            SELECT "Payment ID" AS pid, "Name", "Team Name", "Email",
                   "Total Males", "Total Females"
            FROM public.registrations
            WHERE ("Payment ID"=%s AND "Merged Into" IS NULL) OR "Merged Into"=%s
        ), occupied AS (
            SELECT a."Hostel Name", a."Room Number", count(*) AS beds
            FROM public.allocations a
            CROSS JOIN LATERAL unnest(ARRAY[a."Mem 1", a."Mem 2", a."Mem 3",
                                            a."Mem 4", a."Mem 5"]) AS bed(pid)
            JOIN members m ON lower(btrim(m."Email"))=bed.pid
            GROUP BY 1,2
        )
        SELECT lead."Name", lead."Team Name", lead."Email",
               (SELECT sum("Total Males") FROM members),
               (SELECT sum("Total Females") FROM members),
               o."Hostel Name", o."Room Number", o.beds
        FROM members lead CROSS JOIN occupied o
        WHERE lead.pid=%s ORDER BY 6,7
    """, (pid, pid, pid))
    rows = cur.fetchall()
    if not rows:
        return None, []
    name, team, email, males, females = rows[0][:5]
    return (dict(payment_id=pid, name=name, team=team, email=email, males=males, females=females),
            [dict(hostel=r[5], room=r[6], mine=r[7]) for r in rows])


def recover(get_conn, after_id=0):
    """Claim only explicit missed inserts. Never modify or backfill audit history."""
    if not configured():
        return 0
    recovered = []
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT h.id, h.payment_id, m.key, l.payment_id IS NOT NULL
            FROM public.app_settings m
            JOIN public.allotment_history h
              ON m.key='allocation_email_due:' || h.id AND m.value=h.payment_id
            LEFT JOIN public.allotment_logs l ON l.payment_id=h.payment_id
              AND NOT EXISTS (SELECT 1 FROM public.allotment_history newer
                              WHERE newer.payment_id=h.payment_id AND newer.id>h.id)
            WHERE starts_with(m.key,'allocation_email_due:') AND h.id > %s
            ORDER BY h.id LIMIT 50 FOR UPDATE OF m SKIP LOCKED
        """, (after_id,))
        batch = cur.fetchall()
        for i, pid, key, current in batch:
            try:
                with conn.transaction():
                    if current:
                        booking, rooms = _recovery_snapshot(cur, pid)
                        if booking and rooms:
                            if not enqueue(cur, booking, rooms, i):
                                log.warning("Allocation email recovery invalid recipient event=%s", i)
                                continue
                            recovered.append(i)
                    cur.execute("DELETE FROM public.app_settings WHERE key=%s", (key,))
            except Exception as exc:
                log.error("Allocation email recovery failed event=%s error=%s", i, type(exc).__name__)
    for event in recovered:
        log.info("Allocation email recovered event=%s", event)
    return batch[-1][0] if len(batch) == 50 else 0


class Superseded(Exception):
    pass


def _send(recipient, subject, body, event_key, check_current=None):
    if not configured():
        raise RuntimeError("SMTP delivery disabled")
    if _flag("SMTP_TEST_MODE"):
        recipient = os.environ.get("SMTP_TEST_INBOX", "").strip()
        if not valid_recipient(recipient):
            raise ValueError("SMTP_TEST_INBOX must be a single valid address")
        subject = "[TEST] " + subject
    sender = _sender()
    host = os.environ["SMTP_HOST"]
    msg = EmailMessage()
    msg["From"] = formataddr((os.environ.get("SMTP_FROM_NAME", os.environ.get("ALLOCATION_EMAIL_FROM_NAME", "Techfest Hospitality")), sender))
    msg["To"] = recipient
    msg["Subject"] = subject
    msg["Message-ID"] = f"<hospi-{event_key.replace(':', '-')}@{sender.split('@')[-1]}>"
    if host.lower() == "smtp.resend.com":
        msg["Resend-Idempotency-Key"] = event_key
    msg.set_content(body)
    msg.add_alternative(_html(body), subtype="html")

    security = os.environ.get("SMTP_SECURITY", "starttls").lower()
    if security not in ("starttls", "ssl"):
        raise ValueError("SMTP_SECURITY must be 'starttls' or 'ssl'.")
    if host.lower() == "smtp.gmail.com":
        security = "starttls"
        if not os.environ.get("SMTP_USERNAME") or not os.environ.get("SMTP_PASSWORD"):
            raise ValueError("Gmail SMTP requires username and App Password")
    port = 587 if host.lower() == "smtp.gmail.com" else int(os.environ.get("SMTP_PORT", "465" if security == "ssl" else "587"))
    client_class = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    context = ssl.create_default_context()
    options = {"context": context} if security == "ssl" else {}
    with client_class(host, port, timeout=15, **options) as client:
        if security == "starttls":
            client.starttls(context=context)
        username = os.environ.get("SMTP_USERNAME", "")
        if username:
            client.login(username, os.environ.get("SMTP_PASSWORD", ""))
        if check_current:
            check_current()  # Recheck after slow connect/auth, immediately before DATA.
        client.send_message(msg)


def _rate():
    rate = float(os.environ.get("SMTP_MAX_PER_SECOND", "1"))
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("Invalid SMTP_MAX_PER_SECOND")
    return rate


def _claim(get_conn):
    # The shared gate uses the existing settings table, independent of web
    # connections. Reserve only when a job is due. Never sleep under a lock.
    interval = 1 / _rate()
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE public.allocation_email_outbox SET status='failed', "
                    "last_error='retry_exhausted', locked_at=NULL, updated_at=NOW() "
                    "WHERE attempts >= %s AND (status='pending' OR "
                    "(status='sending' AND locked_at < NOW() - INTERVAL '2 minutes'))", (MAX_ATTEMPTS,))
        cur.execute("""
            SELECT id, event_key, recipient, subject, body, attempts, payment_id
            FROM public.allocation_email_outbox
            WHERE (status='pending' AND next_attempt_at <= NOW())
               OR (status='sending' AND locked_at < NOW() - INTERVAL '2 minutes')
            ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
        """)
        job = cur.fetchone()
        if not job:
            return None, 1
        cur.execute("""
            INSERT INTO public.app_settings AS gate (key, value)
            VALUES ('allocation_email_next_send', (extract(epoch FROM clock_timestamp()) + %s)::text)
            ON CONFLICT (key) DO UPDATE SET
                value=(extract(epoch FROM clock_timestamp()) + %s)::text
            WHERE gate.value::double precision <= extract(epoch FROM clock_timestamp())
            RETURNING key
        """, (interval, interval))
        if not cur.fetchone():
            cur.execute("SELECT value::double precision - extract(epoch FROM clock_timestamp()) "
                        "FROM public.app_settings WHERE key='allocation_email_next_send'")
            return None, max(0.01, min(1, cur.fetchone()[0]))
        cur.execute("SELECT 1 FROM public.allocation_email_outbox WHERE status='sending' "
                    "AND locked_at >= NOW() - INTERVAL '2 minutes' LIMIT 1")
        if cur.fetchone():
            return None, 1
        daily_limit = int(os.environ.get("SMTP_MAX_PER_DAY", "400"))
        if daily_limit <= 0:
            raise ValueError("SMTP_MAX_PER_DAY must be positive")
        cur.execute("SELECT COALESCE(sum(attempts),0) FROM public.allocation_email_outbox "
                    "WHERE sent_at > NOW() - INTERVAL '24 hours' "
                    "OR (attempts > 0 AND updated_at > NOW() - INTERVAL '24 hours')")
        if cur.fetchone()[0] >= daily_limit:
            return None, 60
        cur.execute("UPDATE public.allocation_email_outbox SET status='sending', "
                    "locked_at=NOW(), attempts=attempts+1, updated_at=NOW() WHERE id=%s", (job[0],))
        return job, 0


def _current(cur, event_key, pid, attempt):
    if event_key.startswith("test:"):
        cur.execute("SELECT 1 FROM public.allocation_email_outbox WHERE event_key=%s "
                    "AND status='sending' AND attempts=%s", (event_key, attempt))
        if not cur.fetchone():
            raise Superseded()
        return
    # Reset removes the live log. Both transfer paths write newer history.
    # Match the claim generation too, so a reclaimed worker cannot finish it.
    cur.execute("""
        SELECT 1 FROM public.allocation_email_outbox q
        JOIN public.allotment_logs l ON l.payment_id=q.payment_id
        WHERE q.event_key=%s AND q.payment_id=%s AND q.status='sending' AND q.attempts=%s
          AND q.event_key = 'allocation:' || (
              SELECT max(id) FROM public.allotment_history WHERE payment_id=q.payment_id
          )::text
    """, (event_key, pid, attempt))
    if not cur.fetchone():
        raise Superseded()


def _deliver(get_conn, job):
    job_id, key, recipient, subject, body, previous, pid = job
    attempt = previous + 1

    def check_current():
        with get_conn() as conn, conn.cursor() as cur:
            _current(cur, key, pid, attempt)

    delay = 0
    try:
        check_current()
        _send(recipient, subject, body, key, check_current)
    except Superseded:
        status, error = "failed", "superseded"
        log.info("Allocation email superseded event=%s", key)
    except Exception as exc:
        # SMTP exceptions can contain recipient addresses and provider text.
        code = getattr(exc, "smtp_code", None)
        error = type(exc).__name__ + (f" {code}" if isinstance(code, int) else "")
        status = "failed" if attempt >= MAX_ATTEMPTS else "pending"
        delay = min(15 * 2 ** min(previous, 7), 1800) if status == "pending" else 0
        log.warning("Allocation email event=%s attempt=%d status=%s retry_seconds=%d error=%s",
                    key, attempt, status, delay, error)
    else:
        status, error = "sent", None
        log.info("Allocation email accepted by SMTP server event=%s attempt=%d", key, attempt)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE public.allocation_email_outbox
            SET status=%s, locked_at=NULL, updated_at=NOW(), last_error=%s,
                sent_at=CASE WHEN %s THEN NOW() ELSE NULL END,
                next_attempt_at=NOW() + %s * INTERVAL '1 second'
            WHERE id=%s AND status='sending' AND attempts=%s
        """, (status, error, status == "sent", delay, job_id, attempt))


def send_pending_once(get_conn):
    if not configured():
        return False
    job, _ = _claim(get_conn)
    if job:
        _deliver(get_conn, job)
    return bool(job)


def _connect():
    import psycopg
    return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5)


def run_forever(get_conn=_connect):
    if not configured() or (get_conn is _connect and not os.environ.get("DATABASE_URL")):
        raise RuntimeError("Configure SMTP_ENABLED, SMTP_HOST, SMTP_FROM_EMAIL and DATABASE_URL")
    next_recovery = 0
    after_id = 0
    while True:
        if time.monotonic() >= next_recovery:
            try:
                after_id = recover(get_conn, after_id)
            except Exception as exc:
                log.error("Allocation email recovery unavailable error=%s", type(exc).__name__)
            next_recovery = time.monotonic() + 5
        try:
            job, wait = _claim(get_conn)
            if job:
                _deliver(get_conn, job)
                continue
        except Exception as exc:
            log.error("Allocation email worker poll failed error=%s", type(exc).__name__)
            wait = 5
        time.sleep(wait)


def start_embedded_worker():
    """Start once at web process initialization. Requests never start or wake it."""
    global _worker_running
    if not configured() or os.environ.get("ALLOCATION_EMAIL_WORKER", "embedded") != "embedded":
        return
    with _worker_lock:
        if _worker_running:
            return
        try:
            if not os.environ.get("DATABASE_URL"):
                raise RuntimeError("Missing database configuration")
            threading.Thread(target=run_forever, name="allocation-email-worker", daemon=True).start()
            _worker_running = True
        except Exception as exc:
            log.error("Allocation email worker startup failed error=%s", type(exc).__name__)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    os.environ["ALLOCATION_EMAIL_WORKER"] = "standalone"
    run_forever()
