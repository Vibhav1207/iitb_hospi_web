"""Durable, independent AWS SES v2 allocation confirmation email worker."""

from contextlib import contextmanager
from email.utils import formataddr
import html
import json
import logging
import math
import os
import re
import threading
import time


log = logging.getLogger(__name__)
_worker_lock = threading.Lock()
_worker_running = False

# Hard upper bound: 1 initial attempt + at most 1 retry = 2 total attempts.
HARD_MAX_ATTEMPTS = 2
SUBJECT = "Accommodation Confirmed | Techfest IIT Bombay 2026"
CONTACT_EMAIL = "hospitality@techfest.org"

_PERMANENT_SES_ERRORS = frozenset({
    "MessageRejected",
    "MailFromDomainNotVerifiedException",
    "InvalidParameterValue",
    "BadRequestException",
    "NotFoundException",
    "SendingPausedException",
})


def _flag(name, default=False):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def enabled():
    """Return True when allocation email queueing/delivery is enabled and not in load-test mode."""
    return _flag("EMAIL_ENABLED", False) and not _flag("LOAD_TEST_MODE", False)


def _provider():
    return os.environ.get("EMAIL_PROVIDER", "ses").strip().lower() or "ses"


def _region():
    return os.environ.get("AWS_SES_REGION", os.environ.get("AWS_REGION", "")).strip()


def _sender():
    return os.environ.get("AWS_SES_FROM_EMAIL", "").strip()


def _sender_name():
    return os.environ.get("AWS_SES_FROM_NAME", "Techfest Hospitality").strip() or "Techfest Hospitality"


def configured():
    """Return True when SES configuration is complete and email delivery is enabled."""
    return (
        enabled()
        and _provider() == "ses"
        and bool(_region() and valid_recipient(_sender()))
    )


def max_attempts():
    raw = os.environ.get("EMAIL_MAX_ATTEMPTS", str(HARD_MAX_ATTEMPTS)).strip()
    try:
        val = int(raw)
    except ValueError:
        val = HARD_MAX_ATTEMPTS
    return max(1, min(HARD_MAX_ATTEMPTS, val))


def retry_delay_seconds():
    raw = os.environ.get("EMAIL_RETRY_DELAY_SECONDS", "30").strip()
    try:
        val = int(raw)
    except ValueError:
        val = 30
    return max(5, min(300, val))


def _timeouts():
    try:
        conn_t = max(1.0, float(os.environ.get("EMAIL_CONNECT_TIMEOUT_SECONDS", "3")))
    except ValueError:
        conn_t = 3.0
    try:
        read_t = max(1.0, float(os.environ.get("EMAIL_READ_TIMEOUT_SECONDS", "5")))
    except ValueError:
        read_t = 5.0
    return conn_t, read_t


def _rate():
    raw = os.environ.get("EMAIL_MAX_PER_SECOND", "5").strip()
    rate = float(raw)
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("Invalid EMAIL_MAX_PER_SECOND")
    return rate


def valid_recipient(value):
    s = str(value or "").strip()
    if not s or len(s) > 254:
        return False
    return bool(re.fullmatch(r"[^@\s,;<>\"'\\]+@[^@\s,;<>\"'\\]+\.[^@\s,;<>\"'\\]{2,}", s))


def mask_email(value):
    s = str(value or "").strip()
    if "@" not in s:
        return "***" if s else ""
    local, domain = s.split("@", 1)
    prefix = local[:2] if len(local) > 2 else local[:1]
    return f"{prefix}***@{domain}"


def _one_line(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _gender_label(raw):
    val = str(raw or "").strip().lower()
    if val in ("boys", "male", "m"):
        return "Male"
    if val in ("girls", "female", "f"):
        return "Female"
    return _one_line(raw) or "General"


def build_snapshot(booking, rooms):
    """Build a JSON-serializable, authoritative notification snapshot at commit time."""
    room_items = []
    for r in rooms or []:
        pwd = "" if r.get("password") is None else str(r.get("password"))
        room_items.append({
            "hostel": _one_line(r.get("hostel")),
            "room": "" if r.get("room") is None else str(r.get("room")).strip(),
            "type": _gender_label(r.get("type")),
            "mine": int(r.get("mine") or 0),
            "password": pwd,
        })
    males = int(booking.get("males") or 0)
    females = int(booking.get("females") or 0)
    return {
        "payment_id": str(booking.get("payment_id") or "").strip(),
        "booking_id": str(booking.get("booking_id") or booking.get("payment_id") or "").strip(),
        "name": _one_line(booking.get("name")) or "Participant",
        "team": _one_line(booking.get("team")),
        "males": males,
        "females": females,
        "total_members": males + females,
        "rooms": room_items,
    }


def render_email(snapshot, include_passwords=True, test_mode=False):
    """Render (subject, text_body, html_body) from an authoritative snapshot."""
    include_pwd = include_passwords and _flag("EMAIL_INCLUDE_ROOM_PASSWORDS", True)
    leader = _one_line(snapshot.get("name")) or "Participant"
    if test_mode:
        leader = "Test Participant"
    booking_id = _one_line(snapshot.get("booking_id") or snapshot.get("payment_id")) or "N/A"
    payment_id = _one_line(snapshot.get("payment_id")) or booking_id
    males = int(snapshot.get("males") or 0)
    females = int(snapshot.get("females") or 0)
    total = int(snapshot.get("total_members") or (males + females))
    rooms = snapshot.get("rooms") or []

    subject = ("[TEST] " if test_mode else "") + SUBJECT

    # Plain-text fallback
    txt_lines = [
        "TECHFEST IIT BOMBAY | 30th Edition (16-18 December 2026)",
        "ACCOMMODATION CONFIRMED",
        "",
        f"Dear {leader},",
        "",
        "Your accommodation for Techfest IIT Bombay 2026 has been confirmed.",
        "",
        "BOOKING SUMMARY",
        f"- Booking ID: {booking_id}",
        f"- Payment ID: {payment_id}",
        f"- Total Members: {total} ({males} Male, {females} Female)",
        "",
        "ALLOCATED ROOMS",
    ]
    for r in rooms:
        beds = int(r.get("mine") or 0)
        pwd_display = "[REDACTED IN TEST MODE]" if test_mode else (str(r.get("password") or "") if include_pwd else "Collect at hospitality desk")
        txt_lines.append(
            f"- {r.get('hostel')} | Room {r.get('room')} | {r.get('type')} | "
            f"{beds} {'member' if beds == 1 else 'members'} | Room Password: {pwd_display}"
        )
    txt_lines += [
        "",
        "IMPORTANT: Keep your room lock passwords confidential and share them only with your registered group members.",
        f"Need help? Contact {CONTACT_EMAIL}",
        "",
        "Warm regards,",
        "Hospitality Team, Techfest IIT Bombay",
    ]
    text_body = "\n".join(txt_lines) + "\n"

    # Table-based, inline-CSS, Outlook/Gmail/mobile-compatible HTML
    e = html.escape
    room_cards_html = []
    for r in rooms:
        beds = int(r.get("mine") or 0)
        beds_label = f"{beds} {'Member' if beds == 1 else 'Members'} Allocated"
        pwd_raw = "[REDACTED IN TEST MODE]" if test_mode else (str(r.get("password") or "") if include_pwd else "Collect at desk")
        room_cards_html.append(
            "<tr><td style=\"padding:0 0 14px 0;\">"
            "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" "
            "style=\"border:1px solid #D6E0EE;border-radius:8px;background-color:#F8FAFD;border-collapse:separate;\">"
            "<tr><td style=\"padding:16px 18px;\">"
            "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\">"
            "<tr>"
            f"<td style=\"font-family:Arial,Helvetica,sans-serif;font-size:17px;font-weight:700;color:#0B1F3A;line-height:1.3;\">"
            f"{e(str(r.get('hostel') or ''))} &mdash; Room {e(str(r.get('room') or ''))}</td>"
            f"<td align=\"right\" style=\"font-family:Arial,Helvetica,sans-serif;font-size:12px;font-weight:700;color:#1D3E73;"
            f"text-transform:uppercase;letter-spacing:0.6px;\">{e(str(r.get('type') or ''))}</td>"
            "</tr>"
            "</table>"
            "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" style=\"margin-top:10px;\">"
            "<tr>"
            "<td style=\"font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#334E68;padding:4px 0;\">"
            f"Group Allocation: <strong style=\"color:#0B1F3A;\">{e(beds_label)}</strong></td>"
            "</tr>"
            "<tr>"
            "<td style=\"padding-top:8px;\">"
            "<table role=\"presentation\" cellpadding=\"0\" cellspacing=\"0\" "
            "style=\"background-color:#0B1F3A;border-radius:6px;\">"
            "<tr><td style=\"padding:8px 14px;font-family:'Courier New',Courier,monospace;font-size:14px;color:#FFFFFF;\">"
            f"<span style=\"font-family:Arial,Helvetica,sans-serif;font-size:11px;color:#B8C9E2;text-transform:uppercase;letter-spacing:0.8px;\">"
            f"Room Password:</span> &nbsp;<strong style=\"font-size:16px;letter-spacing:1px;\">{e(pwd_raw)}</strong>"
            "</td></tr></table>"
            "</td>"
            "</tr>"
            "</table>"
            "</td></tr></table>"
            "</td></tr>"
        )

    cards_block = "".join(room_cards_html) or (
        "<tr><td style=\"font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#334E68;\">"
        "No rooms attached to this snapshot.</td></tr>"
    )

    html_body = (
        "<!DOCTYPE html PUBLIC \"-//W3C//DTD XHTML 1.0 Transitional//EN\" "
        "\"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd\">"
        "<html xmlns=\"http://www.w3.org/1999/xhtml\"><head>"
        "<meta http-equiv=\"Content-Type\" content=\"text/html; charset=UTF-8\" />"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\" />"
        f"<title>{e(subject)}</title>"
        "</head>"
        "<body style=\"margin:0;padding:0;background-color:#EEF2F7;-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%;\">"
        "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" style=\"background-color:#EEF2F7;\">"
        "<tr><td align=\"center\" style=\"padding:24px 12px;\">"
        "<table role=\"presentation\" width=\"600\" cellpadding=\"0\" cellspacing=\"0\" "
        "style=\"width:100%;max-width:600px;background-color:#FFFFFF;border-radius:10px;overflow:hidden;border:1px solid #D6E0EE;\">"
        # Header
        "<tr><td style=\"background-color:#0B1F3A;padding:28px 28px 24px 28px;\">"
        "<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:11px;font-weight:700;color:#9FB6D4;"
        "letter-spacing:1.4px;text-transform:uppercase;\">Techfest IIT Bombay &bull; 30th Edition &bull; 16&ndash;18 December 2026</div>"
        "<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:24px;font-weight:700;color:#FFFFFF;margin-top:8px;line-height:1.25;\">"
        "Accommodation Confirmed</div>"
        "</td></tr>"
        # Greeting & Summary
        "<tr><td style=\"padding:24px 28px 8px 28px;font-family:Arial,Helvetica,sans-serif;font-size:15px;color:#1F2D3D;line-height:1.6;\">"
        f"Dear <strong>{e(leader)}</strong>,<br /><br />"
        "Your accommodation for <strong>Techfest IIT Bombay 2026</strong> has been confirmed. "
        "Please review your booking summary and room access details below."
        "</td></tr>"
        "<tr><td style=\"padding:12px 28px 18px 28px;\">"
        "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" "
        "style=\"background-color:#F4F7FB;border:1px solid #D6E0EE;border-radius:8px;\">"
        "<tr><td style=\"padding:16px 18px;\">"
        "<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:11px;font-weight:700;color:#1D3E73;"
        "text-transform:uppercase;letter-spacing:1px;margin-bottom:10px;\">Booking Summary</div>"
        "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" "
        "style=\"font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1F2D3D;\">"
        f"<tr><td style=\"padding:4px 0;color:#52657A;width:44%;\">Booking ID</td>"
        f"<td style=\"padding:4px 0;font-weight:700;color:#0B1F3A;\">{e(booking_id)}</td></tr>"
        f"<tr><td style=\"padding:4px 0;color:#52657A;\">Payment ID</td>"
        f"<td style=\"padding:4px 0;font-weight:700;color:#0B1F3A;\">{e(payment_id)}</td></tr>"
        f"<tr><td style=\"padding:4px 0;color:#52657A;\">Total Members</td>"
        f"<td style=\"padding:4px 0;font-weight:700;color:#0B1F3A;\">{total} "
        f"({males} Male, {females} Female)</td></tr>"
        "</table>"
        "</td></tr></table>"
        "</td></tr>"
        # Rooms
        "<tr><td style=\"padding:4px 28px 10px 28px;\">"
        "<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:12px;font-weight:700;color:#1D3E73;"
        "text-transform:uppercase;letter-spacing:1px;margin-bottom:12px;\">Allocated Rooms</div>"
        "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\">"
        f"{cards_block}"
        "</table>"
        "</td></tr>"
        # Confidentiality note
        "<tr><td style=\"padding:6px 28px 24px 28px;\">"
        "<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" "
        "style=\"background-color:#FFF9EB;border-left:4px solid #C68A12;border-radius:4px;\">"
        "<tr><td style=\"padding:12px 14px;font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#5C4308;line-height:1.5;\">"
        "<strong>Security Notice:</strong> Please keep your room lock passwords confidential and share them only with your registered group members. "
        "Carry a valid government/college photo ID for check-in."
        "</td></tr></table>"
        "</td></tr>"
        # Footer
        "<tr><td style=\"background-color:#F4F7FB;border-top:1px solid #D6E0EE;padding:18px 28px;"
        "font-family:Arial,Helvetica,sans-serif;font-size:12px;color:#52657A;line-height:1.6;\">"
        f"Questions or check-in assistance? Email <a href=\"mailto:{e(CONTACT_EMAIL)}\" "
        f"style=\"color:#1D3E73;font-weight:700;text-decoration:none;\">{e(CONTACT_EMAIL)}</a>.<br />"
        "Techfest IIT Bombay &bull; Hospitality Desk"
        "</td></tr>"
        "</table>"
        "</td></tr></table>"
        "</body></html>"
    )
    return subject, text_body, html_body


@contextmanager
def _bounded_savepoint(cur):
    with cur.connection.transaction():
        cur.execute("SELECT current_setting('statement_timeout'), current_setting('lock_timeout')")
        statement, lock = cur.fetchone()
        cur.execute("SET LOCAL statement_timeout = '250ms'")
        cur.execute("SET LOCAL lock_timeout = '50ms'")
        yield
        cur.execute(
            "SELECT set_config('statement_timeout', %s, true), "
            "set_config('lock_timeout', %s, true)",
            (statement, lock),
        )


def enqueue_safely(cur, booking, rooms, history_id):
    """Persist durable email intent inside the allocation transaction without blocking or network I/O."""
    if not enabled():
        return
    try:
        with _bounded_savepoint(cur):
            enqueue(cur, booking, rooms, history_id)
    except Exception as exc:
        try:
            with _bounded_savepoint(cur):
                cur.execute(
                    "INSERT INTO public.app_settings (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO NOTHING",
                    (f"allocation_email_due:{history_id}", booking["payment_id"]),
                )
        except Exception as marker_error:
            log.critical(
                "Allocation email intent unavailable event=%s queue_error=%s marker_error=%s",
                history_id, type(exc).__name__, type(marker_error).__name__,
            )
        else:
            log.error(
                "Allocation email enqueue recovery pending event=%s error=%s",
                history_id, type(exc).__name__,
            )


def enqueue(cur, booking, rooms, history_id):
    """Insert an email notification job into allocation_email_outbox without rendering HTML."""
    if not enabled():
        return False
    raw_email = str(booking.get("email") or "").strip()
    snapshot = build_snapshot(booking, rooms)
    if not raw_email:
        status = "skipped_missing_email"
        last_error = "missing_email"
    elif not valid_recipient(raw_email):
        status = "skipped_invalid_email"
        last_error = "invalid_email_syntax"
    else:
        status = "pending"
        last_error = None

    cur.execute(
        "INSERT INTO public.allocation_email_outbox "
        "(event_key, payment_id, recipient, subject, body, status, last_error, provider, payload_json) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, 'ses', %s::jsonb) "
        "ON CONFLICT (event_key) DO NOTHING",
        (
            f"allocation:{history_id}",
            snapshot["payment_id"],
            raw_email,
            SUBJECT,
            "",
            status,
            last_error,
            json.dumps(snapshot),
        ),
    )
    return status == "pending"


def statuses(cur, roots):
    result = {}
    try:
        with _bounded_savepoint(cur):
            cur.execute(
                """
                SELECT DISTINCT ON (h.payment_id) h.payment_id, h.id, m.key IS NOT NULL
                FROM public.allotment_history h
                LEFT JOIN public.app_settings m
                  ON m.key = 'allocation_email_due:' || h.id AND m.value = h.payment_id
                WHERE h.payment_id = ANY(%s)
                ORDER BY h.payment_id, h.id DESC
                """,
                (roots,),
            )
            latest = {}
            for pid, i, due in cur.fetchall():
                latest[f"allocation:{i}"] = pid
                if due:
                    result[pid] = "recovery"
        if latest:
            with _bounded_savepoint(cur):
                cur.execute(
                    "SELECT event_key, status, last_error = 'superseded' "
                    "FROM public.allocation_email_outbox WHERE event_key = ANY(%s)",
                    (list(latest),),
                )
                for key, status, stale in cur.fetchall():
                    result[latest[key]] = "superseded" if stale else status
    except Exception as exc:
        log.error("Allocation email status unavailable error=%s", type(exc).__name__)
    return result


def _recovery_snapshot(cur, pid):
    cur.execute(
        """
        WITH members AS (
            SELECT "Payment ID" AS pid, "Name", "Team Name", "Email",
                   "Total Males", "Total Females"
            FROM public.registrations
            WHERE ("Payment ID" = %s AND "Merged Into" IS NULL) OR "Merged Into" = %s
        ), occupied AS (
            SELECT a."Hostel Name", a."Room Number", count(*) AS beds
            FROM public.allocations a
            CROSS JOIN LATERAL unnest(ARRAY[a."Mem 1", a."Mem 2", a."Mem 3",
                                            a."Mem 4", a."Mem 5"]) AS bed(pid)
            JOIN members m ON m.pid = bed.pid
            GROUP BY 1, 2
        )
        SELECT lead."Name", lead."Team Name", lead."Email",
               (SELECT sum("Total Males") FROM members),
               (SELECT sum("Total Females") FROM members),
               o."Hostel Name", o."Room Number", o.beds,
               r."Hostel Type", r."Password"
        FROM members lead
        CROSS JOIN occupied o
        JOIN public.rooms r
          ON r."Hostel Name" = o."Hostel Name" AND r."Room Number" = o."Room Number"
        WHERE lead.pid = %s
        ORDER BY 6, 7
        """,
        (pid, pid, pid),
    )
    rows = cur.fetchall()
    if not rows:
        return None, []
    name, team, email, males, females = rows[0][:5]
    return (
        dict(payment_id=pid, name=name, team=team, email=email, males=males, females=females),
        [dict(hostel=r[5], room=r[6], mine=r[7], type=r[8], password=r[9]) for r in rows],
    )


def recover(get_conn, after_id=0):
    """Claim only explicit missed inserts. Never modify or backfill historical audit rows."""
    if not enabled():
        return 0
    recovered = []
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT h.id, h.payment_id, m.key, l.payment_id IS NOT NULL
            FROM public.app_settings m
            JOIN public.allotment_history h
              ON m.key = 'allocation_email_due:' || h.id AND m.value = h.payment_id
            LEFT JOIN public.allotment_logs l ON l.payment_id = h.payment_id
              AND NOT EXISTS (SELECT 1 FROM public.allotment_history newer
                              WHERE newer.payment_id = h.payment_id AND newer.id > h.id)
            WHERE starts_with(m.key, 'allocation_email_due:') AND h.id > %s
            ORDER BY h.id LIMIT 50 FOR UPDATE OF m SKIP LOCKED
            """,
            (after_id,),
        )
        batch = cur.fetchall()
        for i, pid, key, current in batch:
            try:
                with conn.transaction():
                    if current:
                        booking, rooms = _recovery_snapshot(cur, pid)
                        if booking and rooms:
                            enqueue(cur, booking, rooms, i)
                            recovered.append(i)
                    cur.execute("DELETE FROM public.app_settings WHERE key = %s", (key,))
            except Exception as exc:
                log.error("Allocation email recovery failed event=%s error=%s", i, type(exc).__name__)
    for event in recovered:
        log.info("Allocation email recovered event=%s", event)
    return batch[-1][0] if len(batch) == 50 else 0


class Superseded(Exception):
    pass


class AmbiguousSendError(Exception):
    pass


class PermanentSendError(Exception):
    pass


class TemporarySendError(Exception):
    pass


def _ses_client():
    import boto3
    from botocore.config import Config

    conn_t, read_t = _timeouts()
    # total_max_attempts=1 disables botocore automatic retries so our 2-attempt ceiling is exact.
    cfg = Config(
        region_name=_region(),
        connect_timeout=conn_t,
        read_timeout=read_t,
        retries={"total_max_attempts": 1},
    )
    return boto3.client("sesv2", config=cfg)


def _send_via_ses(recipient, snapshot, event_key, check_current=None):
    if not configured():
        raise PermanentSendError("ses_not_configured")

    test_mode = _flag("EMAIL_TEST_MODE", True)
    target_recipient = recipient
    if test_mode:
        target_recipient = os.environ.get("EMAIL_TEST_INBOX", "").strip()
        if not valid_recipient(target_recipient):
            raise PermanentSendError("invalid_test_inbox")
    elif not valid_recipient(target_recipient):
        raise PermanentSendError("invalid_email_syntax")

    subject, text_body, html_body = render_email(snapshot, include_passwords=True, test_mode=test_mode)
    from_addr = formataddr((_sender_name(), _sender()))

    if check_current:
        check_current()

    client = _ses_client()
    safe_tag = re.sub(r"[^A-Za-z0-9_-]", "_", str(event_key))[:64] or "allotment"

    from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError, EndpointConnectionError

    try:
        resp = client.send_email(
            FromEmailAddress=from_addr,
            Destination={"ToAddresses": [target_recipient]},
            Content={
                "Simple": {
                    "Subject": {"Data": subject, "Charset": "UTF-8"},
                    "Body": {
                        "Html": {"Data": html_body, "Charset": "UTF-8"},
                        "Text": {"Data": text_body, "Charset": "UTF-8"},
                    },
                }
            },
            EmailTags=[
                {"Name": "app", "Value": "techfest_hospitality"},
                {"Name": "event_key", "Value": safe_tag},
            ],
        )
        return str(resp.get("MessageId") or "")
    except ClientError as exc:
        err = exc.response.get("Error", {})
        code = str(err.get("Code") or "ClientError")
        http_status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)
        if code in _PERMANENT_SES_ERRORS or (400 <= http_status < 500 and http_status != 429):
            raise PermanentSendError(f"ses_{code}") from exc
        raise TemporarySendError(f"ses_{code}") from exc
    except (ConnectTimeoutError, EndpointConnectionError) as exc:
        raise TemporarySendError(f"ses_{type(exc).__name__}") from exc
    except ReadTimeoutError as exc:
        # Request was transmitted; SES may have already accepted the email.
        raise AmbiguousSendError(f"ses_{type(exc).__name__}") from exc
    except Exception as exc:
        raise AmbiguousSendError(f"ses_{type(exc).__name__}") from exc


def is_paused(cur):
    cur.execute("SELECT value FROM public.app_settings WHERE key = 'email_delivery_paused'")
    row = cur.fetchone()
    return bool(row and str(row[0]).strip().lower() in ("1", "true", "yes"))


def _claim(get_conn):
    """Claim one due SES job using FOR UPDATE SKIP LOCKED. Never claims legacy provider='smtp' rows."""
    interval = 1.0 / _rate()
    cap = max_attempts()
    with get_conn() as conn, conn.cursor() as cur:
        if is_paused(cur):
            return None, 5
        cur.execute(
            "UPDATE public.allocation_email_outbox "
            "SET status = 'failed', last_error = COALESCE(last_error, 'retry_exhausted'), "
            "    locked_at = NULL, updated_at = NOW() "
            "WHERE provider = 'ses' AND attempts >= %s "
            "  AND (status = 'pending' OR (status = 'sending' AND locked_at < NOW() - INTERVAL '2 minutes'))",
            (cap,),
        )
        # Reclaim stale 'sending' leases conservatively: if an attempt crashed after
        # incrementing attempts, mark uncertain if it already reached cap, else allow retry.
        cur.execute(
            """
            SELECT id, event_key, recipient, subject, body, attempts, payment_id, payload_json
            FROM public.allocation_email_outbox
            WHERE provider = 'ses'
              AND (
                    (status = 'pending' AND next_attempt_at <= NOW())
                 OR (status = 'sending' AND locked_at < NOW() - INTERVAL '2 minutes')
              )
            ORDER BY id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """
        )
        job = cur.fetchone()
        if not job:
            return None, 1
        cur.execute(
            """
            INSERT INTO public.app_settings AS gate (key, value)
            VALUES ('allocation_email_next_send', (extract(epoch FROM clock_timestamp()) + %s)::text)
            ON CONFLICT (key) DO UPDATE SET
                value = (extract(epoch FROM clock_timestamp()) + %s)::text
            WHERE gate.value::double precision <= extract(epoch FROM clock_timestamp())
            RETURNING key
            """,
            (interval, interval),
        )
        if not cur.fetchone():
            cur.execute(
                "SELECT value::double precision - extract(epoch FROM clock_timestamp()) "
                "FROM public.app_settings WHERE key = 'allocation_email_next_send'"
            )
            row = cur.fetchone()
            wait_sec = row[0] if row and row[0] is not None else 0.2
            return None, max(0.01, min(1.0, float(wait_sec)))
        cur.execute(
            "UPDATE public.allocation_email_outbox "
            "SET status = 'sending', locked_at = NOW(), last_attempt_at = NOW(), "
            "    attempts = attempts + 1, updated_at = NOW() "
            "WHERE id = %s",
            (job[0],),
        )
        conn.commit()
        return job, 0


def _current(cur, event_key, pid, attempt):
    if event_key.startswith("test:"):
        cur.execute(
            "SELECT 1 FROM public.allocation_email_outbox "
            "WHERE event_key = %s AND status = 'sending' AND attempts = %s",
            (event_key, attempt),
        )
        if not cur.fetchone():
            raise Superseded()
        return
    cur.execute(
        """
        SELECT 1 FROM public.allocation_email_outbox q
        JOIN public.allotment_logs l ON l.payment_id = q.payment_id
        WHERE q.event_key = %s AND q.payment_id = %s AND q.status = 'sending' AND q.attempts = %s
          AND q.event_key = 'allocation:' || (
              SELECT max(id) FROM public.allotment_history WHERE payment_id = q.payment_id
          )::text
        """,
        (event_key, pid, attempt),
    )
    if not cur.fetchone():
        raise Superseded()


def _deliver(get_conn, job):
    job_id, key, recipient, subject, body, previous, pid, payload_json = job
    attempt = previous + 1
    cap = max_attempts()

    def check_current():
        with get_conn() as conn, conn.cursor() as cur:
            _current(cur, key, pid, attempt)

    snapshot = payload_json if isinstance(payload_json, dict) else (json.loads(payload_json) if payload_json else None)
    delay = 0
    message_id = None

    try:
        if not str(recipient or "").strip():
            status, error = "skipped_missing_email", "missing_email"
        elif not valid_recipient(recipient):
            status, error = "skipped_invalid_email", "invalid_email_syntax"
        else:
            check_current()
            if not snapshot:
                with get_conn() as conn, conn.cursor() as cur:
                    booking, rooms = _recovery_snapshot(cur, pid)
                    if not booking or not rooms:
                        raise Superseded()
                    snapshot = build_snapshot(booking, rooms)
            message_id = _send_via_ses(recipient, snapshot, key, check_current)
            status, error = "sent", None
            log.info(
                "Allocation email accepted by AWS SES event=%s attempt=%d to=%s message_id=%s",
                key, attempt, mask_email(recipient), message_id,
            )
    except Superseded:
        status, error = "superseded", "superseded"
        log.info("Allocation email superseded event=%s", key)
    except AmbiguousSendError as exc:
        status, error = "uncertain", str(exc)[:120]
        log.warning("Allocation email uncertain outcome event=%s attempt=%d error=%s", key, attempt, error)
    except PermanentSendError as exc:
        status, error = "failed", str(exc)[:120]
        log.warning("Allocation email permanent failure event=%s attempt=%d error=%s", key, attempt, error)
    except TemporarySendError as exc:
        error = str(exc)[:120]
        if attempt >= cap:
            status = "failed"
            delay = 0
        else:
            status = "pending"
            delay = retry_delay_seconds()
        log.warning(
            "Allocation email temporary failure event=%s attempt=%d status=%s retry_seconds=%d error=%s",
            key, attempt, status, delay, error,
        )
    except Exception as exc:
        error = f"unexpected_{type(exc).__name__}"
        status = "uncertain"
        log.warning("Allocation email unexpected outcome event=%s attempt=%d error=%s", key, attempt, error)

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE public.allocation_email_outbox
            SET status = %s,
                locked_at = NULL,
                updated_at = NOW(),
                last_error = %s,
                ses_message_id = COALESCE(%s, ses_message_id),
                sent_at = CASE WHEN %s THEN NOW() ELSE sent_at END,
                next_attempt_at = NOW() + (%s * INTERVAL '1 second')
            WHERE id = %s AND status = 'sending' AND attempts = %s
            """,
            (status, error, message_id, status == "sent", delay, job_id, attempt),
        )
        conn.commit()


def dashboard_summary(cur, limit=50):
    """Return sanitized SES outbox metrics and recent rows for the Admin Email Dashboard."""
    cur.execute(
        """
        SELECT
            count(*),
            count(*) FILTER (WHERE status = 'pending'),
            count(*) FILTER (WHERE status = 'sending'),
            count(*) FILTER (WHERE status = 'sent'),
            count(*) FILTER (WHERE status = 'delivered'),
            count(*) FILTER (WHERE status = 'skipped_missing_email'),
            count(*) FILTER (WHERE status = 'skipped_invalid_email'),
            count(*) FILTER (WHERE status = 'failed'),
            count(*) FILTER (WHERE status = 'uncertain'),
            count(*) FILTER (WHERE status = 'bounced'),
            count(*) FILTER (WHERE status = 'superseded' OR last_error = 'superseded')
        FROM public.allocation_email_outbox
        """
    )
    row = cur.fetchone()
    counts = {
        "total": row[0],
        "pending": row[1],
        "sending": row[2],
        "sent": row[3],
        "delivered": row[4],
        "skipped_missing_email": row[5],
        "skipped_invalid_email": row[6],
        "failed": row[7],
        "uncertain": row[8],
        "bounced": row[9],
        "superseded": row[10],
    }
    cur.execute(
        """
        SELECT id, event_key, payment_id, recipient, status, attempts,
               last_attempt_at, next_attempt_at, ses_message_id, last_error, provider, updated_at
        FROM public.allocation_email_outbox
        ORDER BY id DESC
        LIMIT %s
        """,
        (limit,),
    )
    jobs = []
    for r in cur.fetchall():
        jobs.append({
            "id": r[0],
            "event_key": r[1],
            "payment_id": r[2],
            "recipient_masked": mask_email(r[3]),
            "status": r[4],
            "attempts": r[5],
            "last_attempt_at": r[6].isoformat() if r[6] else None,
            "next_attempt_at": r[7].isoformat() if r[7] else None,
            "ses_message_id": r[8],
            "last_error": r[9],
            "provider": r[10],
            "updated_at": r[11].isoformat() if r[11] else None,
        })
    return {
        "enabled": enabled(),
        "configured": configured(),
        "provider": _provider(),
        "region": _region(),
        "paused": is_paused(cur),
        "max_attempts": max_attempts(),
        "test_mode": _flag("EMAIL_TEST_MODE", True),
        "counts": counts,
        "jobs": jobs,
    }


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
        raise RuntimeError(
            "Configure EMAIL_ENABLED=true, EMAIL_PROVIDER=ses, AWS_SES_REGION, "
            "AWS_SES_FROM_EMAIL and DATABASE_URL"
        )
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
    """Start only if EMAIL_WORKER=embedded; standalone systemd service is used in AWS."""
    global _worker_running
    worker_mode = os.environ.get("EMAIL_WORKER", "standalone").strip().lower()
    if not configured() or worker_mode != "embedded":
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


def wake_worker(get_conn=None):
    """Compatibility hook for web requests; no-op when EMAIL_WORKER=standalone."""
    start_embedded_worker()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    os.environ["EMAIL_WORKER"] = "standalone"
    run_forever()
