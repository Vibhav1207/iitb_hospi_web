"""Durable, asynchronous SMTP notices for newly allotted bookings."""

import logging
import os
import re
import smtplib
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr


log = logging.getLogger(__name__)
_worker_lock = threading.Lock()
_worker_running = False
_wake = threading.Event()
MAX_ATTEMPTS = 8


def configured():
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("ALLOCATION_EMAIL_FROM"))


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
    lines += ["", "Please keep this email or your Payment ID for check-in.", "", "Techfest Hospitality"]
    return f"Techfest hospitality room allotment — {group}", "\n".join(lines) + "\n"


def enqueue(cur, booking, rooms, history_id):
    """Queue one notice per allotment event inside the allotment transaction."""
    if not configured():
        return False
    recipient = str(booking.get("email") or "").strip()
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", recipient):
        log.warning("Allocation email skipped for %s: no valid lead email", booking["payment_id"])
        return False
    subject, body = _message(booking, rooms)
    cur.execute(
        "INSERT INTO public.allocation_email_outbox "
        "(event_key, payment_id, recipient, subject, body) VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT (event_key) DO NOTHING",
        (f"allocation:{history_id}", booking["payment_id"], recipient, subject, body),
    )
    return True


def _send(recipient, subject, body, event_key):
    sender = os.environ["ALLOCATION_EMAIL_FROM"].strip()
    host = os.environ["SMTP_HOST"]
    msg = EmailMessage()
    msg["From"] = formataddr((os.environ.get("ALLOCATION_EMAIL_FROM_NAME", "Techfest Hospitality"), sender))
    msg["To"] = recipient
    msg["Subject"] = subject
    msg["Message-ID"] = f"<hospi-{event_key.replace(':', '-')}@{sender.split('@')[-1]}>"
    if host.lower() == "smtp.resend.com":
        msg["Resend-Idempotency-Key"] = event_key
    msg.set_content(body)

    security = os.environ.get("SMTP_SECURITY", "starttls").lower()
    if security not in ("starttls", "ssl"):
        raise ValueError("SMTP_SECURITY must be 'starttls' or 'ssl'.")
    port = int(os.environ.get("SMTP_PORT", "465" if security == "ssl" else "587"))
    client_class = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    with client_class(host, port, timeout=15) as client:
        if security == "starttls":
            client.starttls()
        username = os.environ.get("SMTP_USERNAME", "")
        if username:
            client.login(username, os.environ.get("SMTP_PASSWORD", ""))
        client.send_message(msg)


def send_pending_once(get_conn):
    """Claim and send one due notice. Returns True when a job was attempted."""
    if not configured():
        return False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, event_key, recipient, subject, body, attempts "
                "FROM public.allocation_email_outbox "
                "WHERE (status = 'pending' AND next_attempt_at <= NOW()) "
                "OR (status = 'sending' AND locked_at < NOW() - INTERVAL '2 minutes') "
                "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1"
            )
            job = cur.fetchone()
            if not job:
                return False
            job_id, event_key, recipient, subject, body, attempts = job
            cur.execute(
                "UPDATE public.allocation_email_outbox SET status = 'sending', "
                "locked_at = NOW(), attempts = attempts + 1, updated_at = NOW() WHERE id = %s",
                (job_id,),
            )
            conn.commit()

    try:
        _send(recipient, subject, body, event_key)
    except Exception as exc:
        log.exception("Allocation email attempt failed for %s", event_key)
        next_status = "failed" if attempts + 1 >= MAX_ATTEMPTS else "pending"
        delay = min(15 * 2 ** attempts, 1800)
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.allocation_email_outbox SET status = %s, locked_at = NULL, "
                    "next_attempt_at = NOW() + (%s * INTERVAL '1 second'), "
                    "last_error = %s, updated_at = NOW() WHERE id = %s AND status = 'sending'",
                    (next_status, delay, str(exc)[:500], job_id),
                )
                conn.commit()
    else:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.allocation_email_outbox SET status = 'sent', sent_at = NOW(), "
                    "locked_at = NULL, last_error = NULL, updated_at = NOW() "
                    "WHERE id = %s AND status = 'sending'",
                    (job_id,),
                )
                conn.commit()
    return True


def wake_worker(get_conn):
    """Start or wake a polling worker; DB claims coordinate multiple web workers."""
    global _worker_running
    if not configured():
        return
    with _worker_lock:
        if _worker_running:
            _wake.set()
            return
        _worker_running = True

    def run():
        global _worker_running
        try:
            while True:
                try:
                    while send_pending_once(get_conn):
                        pass
                except Exception:
                    log.exception("Allocation email worker could not poll the outbox")
                _wake.wait(5.0)
                _wake.clear()
        finally:
            with _worker_lock:
                _worker_running = False

    threading.Thread(target=run, name="allocation-email-worker", daemon=True).start()
    _wake.set()


def run_forever():
    """Optional dedicated worker process for hosts that suspend idle web services."""
    import psycopg

    if not configured():
        raise RuntimeError("Configure SMTP_HOST and ALLOCATION_EMAIL_FROM before starting the email worker.")
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url:
        raise RuntimeError("DATABASE_URL is required for the email worker.")
    while True:
        try:
            if send_pending_once(lambda: psycopg.connect(db_url, connect_timeout=10)):
                continue
        except Exception:
            log.exception("Allocation email worker could not poll the outbox")
        time.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_forever()
