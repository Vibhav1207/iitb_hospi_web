"""Durable, asynchronous email notices for newly allotted bookings."""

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
from functools import lru_cache


log = logging.getLogger(__name__)
_worker_lock = threading.Lock()
_worker_running = False
MAX_ATTEMPTS = 8


def _provider():
    return os.getenv("ALLOCATION_EMAIL_PROVIDER", "smtp").strip().lower()


def configured():
    if _provider() == "ses":
        return bool(os.getenv("AWS_REGION", "").strip() and os.getenv("SENDER_EMAIL", "").strip())
    return _provider() == "smtp" and bool(os.getenv("SMTP_HOST") and os.getenv("ALLOCATION_EMAIL_FROM"))


def _one_line(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _db_error_details(exc):
    """Return safe database diagnostics without logging SQL or row data."""
    sqlstate = getattr(exc, "sqlstate", None)
    diag = getattr(exc, "diag", None)
    column = getattr(diag, "column_name", None) if diag else None
    if not column:
        match = re.search(r"\bcolumn\s+[\\\"']?([A-Za-z_][A-Za-z0-9_]*)", str(exc), re.I)
        column = match.group(1) if match else None
    return type(exc).__name__, str(sqlstate or "unknown"), str(column or "unknown")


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


def eligible(booking):
    recipient = str(booking.get("email") or "").strip()
    return configured() and bool(re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", recipient))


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
            JOIN members m ON m.pid=bed.pid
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
                            else:
                                recovered.append(i)
                    cur.execute("DELETE FROM public.app_settings WHERE key=%s", (key,))
            except Exception as exc:
                log.error("Allocation email recovery failed event=%s error=%s", i, type(exc).__name__)
    for event in recovered:
        log.info("Allocation email recovered event=%s", event)
    return batch[-1][0] if len(batch) == 50 else 0


class Superseded(Exception):
    pass


class SESFailure(Exception):
    def __init__(self, reason, *, permanent=False, cooldown=0):
        super().__init__(reason)
        self.permanent = permanent
        self.cooldown = cooldown


@lru_cache(maxsize=1)
def _ses_client(region):
    import boto3
    from botocore.config import Config
    return boto3.client("sesv2", region_name=region, config=Config(
        connect_timeout=3, read_timeout=8, max_pool_connections=4,
        retries={"total_max_attempts": 1},
    ))


def _send_ses(recipient, subject, body, check_current):
    from botocore.exceptions import (
        ClientError, CredentialRetrievalError, NoCredentialsError, PartialCredentialsError,
    )

    sender = os.environ["SENDER_EMAIL"].strip()
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", sender):
        raise SESFailure("ses_sender_configuration", cooldown=300)
    display = _one_line(os.getenv("SENDER_DISPLAY_NAME", "Techfest Hospitality"))
    try:
        client = _ses_client(os.environ["AWS_REGION"].strip())
        if check_current:
            check_current()
        result = client.send_email(
            FromEmailAddress=formataddr((display, sender)),
            Destination={"ToAddresses": [recipient]},
            Content={"Simple": {
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
            }},
        )
    except (NoCredentialsError, PartialCredentialsError, CredentialRetrievalError):
        raise SESFailure("ses_credentials", cooldown=300) from None
    except ClientError as exc:
        failure = exc.response.get("Error", {})
        code = failure.get("Code")
        detail = failure.get("Message", "").lower()
        if ("daily" in detail and ("quota" in detail or "sending" in detail)) or code in (
            "LimitExceededException", "DailyMessageQuotaExceeded"
        ):
            raise SESFailure("ses_quota", cooldown=3600) from None
        if code in ("TooManyRequestsException", "Throttling", "ThrottlingException"):
            raise SESFailure("ses_throttled", cooldown=15) from None
        if code in ("AccessDenied", "AccessDeniedException", "InvalidClientTokenId", "InvalidAccessKeyId",
                    "UnrecognizedClientException", "ExpiredToken", "ExpiredTokenException",
                    "SignatureDoesNotMatch", "InvalidSignatureException", "AccountSuspendedException",
                    "SendingPausedException", "MailFromDomainNotVerifiedException") or any(
                        term in detail for term in ("not verified", "sandbox")
                    ):
            raise SESFailure("ses_configuration_or_authorization", cooldown=300) from None
        if code in ("MessageRejected", "BadRequestException") and any(
            term in detail for term in ("invalid recipient", "invalid email address", "invalid address",
                                         "missing final '@domain'", "local address contains")
        ):
            raise SESFailure("ses_invalid_recipient", permanent=True) from None
        if code in ("MessageRejected", "BadRequestException", "NotFoundException"):
            raise SESFailure("ses_rejected_review_required", cooldown=300) from None
        raise SESFailure("ses_service_failure") from None
    if not result.get("MessageId"):
        raise SESFailure("ses_missing_acceptance_id")
    return result["MessageId"]


def _send(recipient, subject, body, event_key, check_current=None):
    if _provider() == "ses":
        return _send_ses(recipient, subject, body, check_current)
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
    setting = "SES_MAX_PER_SECOND" if _provider() == "ses" else "SMTP_MAX_PER_SECOND"
    rate = float(os.getenv(setting, "1"))
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError(f"Invalid {setting}")
    return rate


def _claim(get_conn):
    # The shared gate uses the existing settings table, independent of web
    # connections. Reserve only when a job is due. Never sleep under a lock.
    interval = 1 / _rate()
    # Fail before calling SES if its acceptance metadata migration is missing.
    unsent = "AND provider_message_id IS NULL" if _provider() == "ses" else ""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(f"""
            SELECT id, event_key, recipient, subject, body, attempts, payment_id
            FROM public.allocation_email_outbox
            WHERE ((status='pending' AND next_attempt_at <= NOW())
               OR (status='sending' AND locked_at < NOW() - INTERVAL '2 minutes'))
               {unsent}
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
        cur.execute("UPDATE public.allocation_email_outbox SET status='sending', "
                    "locked_at=NOW(), attempts=attempts+1, updated_at=NOW() WHERE id=%s", (job[0],))
        return job, 0


def _current(cur, event_key, pid, attempt):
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

    delay = cooldown = 0
    message_id = None
    try:
        check_current()
        message_id = _send(recipient, subject, body, key, check_current)
    except Superseded:
        status, error = "failed", "superseded"
        log.info("Allocation email superseded event=%s", key)
    except SESFailure as exc:
        error = str(exc)
        cooldown = exc.cooldown
        retry = not exc.permanent and (cooldown >= 300 or attempt < MAX_ATTEMPTS)
        status = "pending" if retry else "failed"
        delay = max(cooldown, min(15 * 2 ** min(previous, 7), 1800)) if retry else 0
        log.warning("Allocation email event=%s attempt=%d status=%s retry_seconds=%d error=%s",
                    key, attempt, status, delay, error)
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
        log.info("Allocation email accepted provider=%s event=%s attempt=%d", _provider(), key, attempt)
    with get_conn() as conn, conn.cursor() as cur:
        acceptance = ", provider_message_id=%s" if _provider() == "ses" and status == "sent" else ""
        params = (status, error, status == "sent", delay, job_id, attempt)
        if acceptance:
            params = params[:4] + (message_id,) + params[4:]
        cur.execute(f"""
            UPDATE public.allocation_email_outbox
            SET status=%s, locked_at=NULL, updated_at=NOW(), last_error=%s,
                sent_at=CASE WHEN %s THEN NOW() ELSE NULL END,
                next_attempt_at=NOW() + %s * INTERVAL '1 second'{acceptance}
            WHERE id=%s AND status='sending' AND attempts=%s
        """, params)
        if cooldown and cur.rowcount:
            cur.execute("""
                INSERT INTO public.app_settings AS gate (key, value)
                VALUES ('allocation_email_next_send',(extract(epoch FROM clock_timestamp()) + %s)::text)
                ON CONFLICT (key) DO UPDATE SET value=greatest(
                    gate.value::double precision, EXCLUDED.value::double precision)::text
            """, (cooldown,))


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
        raise RuntimeError("Configure the selected allocation email provider and DATABASE_URL")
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
            error, sqlstate, column = _db_error_details(exc)
            log.error("Allocation email worker poll failed error=%s sqlstate=%s column=%s",
                      error, sqlstate, column)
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
