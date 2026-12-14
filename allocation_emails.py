"""Durable, independent AWS SES v2 allocation confirmation email worker."""

from contextlib import contextmanager
from email.utils import formataddr
import html
import json
from room_ids import room_id, room_sort_key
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
SUBJECT = "Accommodation Allotted | Techfest IIT Bombay 2026"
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


def build_snapshot(booking, rooms, waiting=None):
    """Build a JSON-serializable, authoritative notification snapshot at commit time."""
    room_items = []
    boys_allotted = 0
    girls_allotted = 0
    for r in rooms or []:
        pwd = "" if r.get("password") is None else str(r.get("password"))
        mine = int(r.get("mine") or 0)
        g_lbl = _gender_label(r.get("type"))
        if g_lbl == "Male":
            boys_allotted += mine
        elif g_lbl == "Female":
            girls_allotted += mine
        room_items.append({
            "hostel": _one_line(r.get("hostel")),
            "room": "" if r.get("room") is None else str(r.get("room")).strip(),
            "type": g_lbl,
            "mine": mine,
            "password": pwd,
        })
    males = int(booking.get("males") or 0)
    females = int(booking.get("females") or 0)
    boys_waiting = int((waiting or {}).get("remaining_males") or 0)
    girls_waiting = int((waiting or {}).get("remaining_females") or 0)
    if waiting is not None:
        allotment_status = str(waiting.get("status") or "FULLY_ALLOTTED")
        boys_allotted = int(waiting.get("allotted_males") if waiting.get("allotted_males") is not None else boys_allotted)
        girls_allotted = int(waiting.get("allotted_females") if waiting.get("allotted_females") is not None else girls_allotted)
    else:
        allotment_status = "FULLY_ALLOTTED"
    return {
        "payment_id": str(booking.get("payment_id") or "").strip(),
        "booking_id": str(booking.get("booking_id") or booking.get("payment_id") or "").strip(),
        "name": _one_line(booking.get("name")) or "Participant",
        "team": _one_line(booking.get("team")),
        "males": males,
        "females": females,
        "total_members": males + females,
        "boys_allotted": boys_allotted,
        "girls_allotted": girls_allotted,
        "boys_waiting": boys_waiting,
        "girls_waiting": girls_waiting,
        "allotment_status": allotment_status,
        "rooms": room_items,
    }


def render_email(snapshot, include_passwords=True, test_mode=False, recipient=None):
    """Render (subject, text_body, html_body) without network or database access."""
    include_pwd = include_passwords and _flag("EMAIL_INCLUDE_ROOM_PASSWORDS", True)
    leader = "Test Participant" if test_mode else (_one_line(snapshot.get("name")) or "Participant")
    registered = "[REDACTED IN TEST MODE]" if test_mode else (_one_line(recipient or snapshot.get("email")) or "Not available")
    males = int(snapshot.get("males") or 0)
    females = int(snapshot.get("females") or 0)
    total = int(snapshot.get("total_members") or (males + females))
    boys_waiting = int(snapshot.get("boys_waiting") or 0)
    girls_waiting = int(snapshot.get("girls_waiting") or 0)
    boys_allotted = int(snapshot.get("boys_allotted") if snapshot.get("boys_allotted") is not None else max(0, males - boys_waiting))
    girls_allotted = int(snapshot.get("girls_allotted") if snapshot.get("girls_allotted") is not None else max(0, females - girls_waiting))
    has_waiting = (boys_waiting > 0 or girls_waiting > 0)
    has_allotted = bool(snapshot.get("rooms"))
    if not has_waiting:
        base_subject = SUBJECT
        heading_title = "Accommodation Allotted"
        intro_line = "Your accommodation for Techfest IIT Bombay 2026 has been successfully allotted. Please find your room allocation and access details below."
    elif has_allotted:
        base_subject = "Partial Accommodation Allotted & Waiting Status | Techfest IIT Bombay 2026"
        heading_title = "Partial Accommodation Allotted"
        intro_line = "Part of your group has been allotted accommodation, and the remaining members have been placed on our priority waiting list."
    else:
        base_subject = "Accommodation Waiting List Confirmation | Techfest IIT Bombay 2026"
        heading_title = "Priority Waiting List Confirmation"
        intro_line = "All eligible beds are currently occupied. Your group has been added to our priority waiting list and will be allotted automatically as soon as beds become available."
    subject = ("[TEST] " if test_mode else "") + base_subject
    e = lambda value: html.escape(str(value if value is not None else ""))
    groups = {"Male": [], "Female": [], "General": []}
    for room in snapshot.get("rooms") or []:
        gender = _gender_label(room.get("type"))
        groups.get(gender, groups["General"]).append(room)

    def password(room):
        if test_mode:
            return "[REDACTED IN TEST MODE]"
        if not include_pwd:
            return "Collect at desk"
        value = room.get("password")
        return str(value) if value is not None and str(value) else "Collect at desk"

    waiting_lines = []
    if has_waiting:
        if males > 0:
            waiting_lines.append(f"Boys' Accommodation: {boys_allotted} of {males} allotted — {boys_waiting} waiting.")
        if females > 0:
            waiting_lines.append(f"Girls' Accommodation: {girls_allotted} of {females} allotted — {girls_waiting} waiting.")
        waiting_lines.append("Remaining waiting participants will be allotted accommodation automatically as soon as eligible beds become available. You do not need to scan your QR code again; an updated email will be sent automatically.")

    txt = [heading_title.upper(), "Techfest IIT Bombay 2026", "", f"Dear {leader},", "",
           intro_line, "",
           "BOOKING SUMMARY", f"Registered email: {registered}", f"Total members: {total}",
           f"Boys: {males}", f"Girls: {females}"]
    if waiting_lines:
        txt.extend(["", "WAITING LIST STATUS", *waiting_lines])
    txt.extend(["", "YOUR ALLOTTED ROOMS"])
    tables = []
    for gender, label, dark, light, pale in (
        ("Male", "Boys Accommodation", "#1d4ed8", "#dbeafe", "#eff6ff"),
        ("Female", "Girls Accommodation", "#be185d", "#fce7f3", "#fdf2f8"),
        ("General", "Other Accommodation", "#475569", "#e2e8f0", "#f8fafc"),
    ):
        rooms = groups[gender]
        if not rooms:
            continue
        count = sum(int(r.get("mine") or 0) for r in rooms)
        heading = f"{label} — {count} {'member' if count == 1 else 'members'}"
        txt.extend(["", heading])
        rows = []
        for r in rooms:
            beds = int(r.get("mine") or 0)
            pwd = password(r)
            txt.append(f"- {r.get('hostel') or ''} | Room {r.get('room') or ''} | {beds} members | Password: {pwd}")
            cells = []
            for i, value in enumerate((r.get("hostel"), r.get("room"), beds, pwd)):
                style = f"border-top:1px solid {light};overflow-wrap:anywhere;"
                if i == 0:
                    style += f"background:{light};"
                if i != 2:
                    style += "font-weight:bold;"
                cells.append(f'<td style="{style}">{e(value)}</td>')
            rows.append(f'<tr style="background:{pale}">' + "".join(cells) + '</tr>')
        tables.append(f'<table width="100%" cellpadding="9" cellspacing="0" style="font-size:13px;margin-bottom:20px;text-align:center;color:{dark};border:1px solid {light};border-collapse:collapse">'
                      f'<tr><th colspan="4" style="background:{dark};color:white;text-align:left;font-size:15px">{e(heading)}</th></tr>'
                      f'<tr style="background:{light}"><th>Hostel</th><th>Room No.</th><th>Members</th><th>Password</th></tr>'
                      + "".join(rows) + '</table>')
    if not tables:
        txt.append("No rooms allotted yet." if has_waiting else "No rooms attached to this snapshot.")
    instructions = "Keep your room passwords confidential and share them only with registered group members. Carry a valid government or college photo ID for check-in."
    guidelines = (
        ("1. Room Lock Password", "Do not change the room lock password assigned by the Hospitality Team. Any participant found changing the assigned password will be fined."),
        ("2. Room Safety", "Do not lock anyone inside the room from the outside under any circumstances. Ensure that all occupants can safely enter and exit the room at all times."),
        ("3. Wristband Safety & Responsibility", "The wristbands provided during the accommodation allotment process are required for entry to the institute premises and various Techfest events. Participants are responsible for keeping their wristbands safe throughout the festival."),
    )
    txt.extend(["", "IMPORTANT INSTRUCTIONS", instructions, "", "IMPORTANT ACCOMMODATION GUIDELINES"])
    for g_title, g_body in guidelines:
        txt.extend([g_title, g_body, ""])
    txt.extend(["Hospitality Team · IIT Bombay", CONTACT_EMAIL, "AN AETHERIAL RENAISSANCE · 2026"])
    text_body = "\n".join(txt) + "\n"
    room_block = "".join(tables) or ("<p>No rooms allotted yet — your group is in the priority waiting list.</p>" if has_waiting else "<p>No rooms attached to this snapshot.</p>")
    waiting_html = ""
    if waiting_lines:
        w_items = "".join(f'<p style="margin:6px 0 0;font-size:13px;color:#78350f">{e(line)}</p>' for line in waiting_lines)
        waiting_html = (
            '<table role="presentation" width="100%" cellpadding="14" cellspacing="0" '
            'style="margin-top:14px;background:#fef3c7;border:1px solid #f59e0b">'
            '<tr><td><b style="color:#92400e;font-size:14px">Priority Waiting List Status</b>'
            f'{w_items}</td></tr></table>'
        )
    guideline_rows = "".join(
        f'<tr><td style="padding:8px 0 0;font-size:13px;line-height:1.5;color:#172033">'
        f'<b style="color:#172033">{e(g_title)}</b><br>{e(g_body)}</td></tr>'
        for g_title, g_body in guidelines
    )
    guidelines_block = (
        '<table role="presentation" width="100%" cellpadding="14" cellspacing="0" '
        'style="margin-top:14px;background:#f8fafc;border:1px solid #e2e8f0">'
        '<tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        '<tr><td style="font-size:14px;font-weight:bold;color:#172033;padding-bottom:4px">'
        'Important Accommodation Guidelines</td></tr>'
        f'{guideline_rows}</table></td></tr></table>'
    )
    html_body = f'''<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(subject)}</title></head>
<body style="margin:0;background:#eef2f7;font-family:Arial,Helvetica,sans-serif;color:#172033">
<table cellpadding="0" cellspacing="0" role="presentation" width="100%"><tr><td align="center" style="padding:16px 8px">
<table cellpadding="0" cellspacing="0" role="presentation" style="width:100%;max-width:600px;background:white" width="600">
<tr><td style="padding:24px;font-size:15px;line-height:1.5">
<h1 style="font-size:24px;margin:0 0 18px;color:#172033">{e(heading_title)}</h1>
<p>Dear {e(leader)},</p><p>{e(intro_line)}</p>
<table role="presentation" width="100%" cellpadding="16" cellspacing="0" style="background:#f1f5f9"><tr><td>
<small>BOOKING SUMMARY</small><p>Registered email<br><b style="overflow-wrap:anywhere">{e(registered)}</b></p>
<table role="presentation" width="100%"><tr><td>Total members<br><b>{total}</b></td><td style="color:#1d4ed8">Boys<br><b>{males}</b></td><td style="color:#be185d">Girls<br><b>{females}</b></td></tr></table>
</td></tr></table>{waiting_html}<h2 style="font-size:20px">Your allotted rooms</h2>{room_block}
<table role="presentation" width="100%" cellpadding="14" cellspacing="0" style="background:#fff8e8;color:#854d0e;font-size:13px;line-height:1.5"><tr><td><b>Important instructions</b><br>{e(instructions)}</td></tr></table>
{guidelines_block}
</td></tr><tr><td style="background:#21191f;color:#e4d5ba;text-align:center;padding:22px"><p>Hospitality Team · IIT Bombay</p><a href="mailto:{e(CONTACT_EMAIL)}" style="color:white">{e(CONTACT_EMAIL)}</a><p style="font-size:11px">AN AETHERIAL RENAISSANCE · 2026</p></td></tr>
</table></td></tr></table></body></html>'''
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


def enqueue_safely(cur, booking, rooms, history_id, waiting=None, state_sig=None):
    """Persist durable email intent inside the allocation transaction without blocking or network I/O."""
    if not enabled():
        return False
    try:
        with _bounded_savepoint(cur):
            return bool(enqueue(cur, booking, rooms, history_id, waiting=waiting, state_sig=state_sig))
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
            return False
        else:
            log.error(
                "Allocation email enqueue recovery pending event=%s error=%s",
                history_id, type(exc).__name__,
            )
            return True


def enqueue(cur, booking, rooms, history_id, waiting=None, state_sig=None):
    """Insert an email notification job into allocation_email_outbox without rendering HTML."""
    if not enabled():
        return False
    raw_email = str(booking.get("email") or "").strip()
    snapshot = build_snapshot(booking, rooms, waiting=waiting)
    if not raw_email:
        status = "skipped_missing_email"
        last_error = "missing_email"
    elif not valid_recipient(raw_email):
        status = "skipped_invalid_email"
        last_error = "invalid_email_syntax"
    else:
        status = "pending"
        last_error = None

    ev_key = f"allocation:{history_id}:{state_sig}" if state_sig else f"allocation:{history_id}"
    if state_sig:
        cur.execute(
            "SELECT 1 FROM public.allocation_email_outbox "
            "WHERE payment_id = %s AND event_key LIKE %s LIMIT 1",
            (snapshot["payment_id"], f"%:{state_sig}"),
        )
        if cur.fetchone():
            return True
    subj = (
        SUBJECT
        if snapshot.get("allotment_status") == "FULLY_ALLOTTED"
        else ("Partial Accommodation Allotted & Waiting Status | Techfest IIT Bombay 2026"
              if snapshot.get("rooms")
              else "Accommodation Waiting List Confirmation | Techfest IIT Bombay 2026")
    )
    cur.execute(
        "INSERT INTO public.allocation_email_outbox "
        "(event_key, payment_id, recipient, subject, body, status, last_error, provider, payload_json) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, 'ses', %s::jsonb) "
        "ON CONFLICT (event_key) DO NOTHING",
        (
            ev_key,
            snapshot["payment_id"],
            raw_email,
            subj,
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
                latest[i] = pid
                if due:
                    result[pid] = "recovery"
        if latest:
            with _bounded_savepoint(cur):
                exact_keys = [f"allocation:{i}" for i in latest]
                prefixes = [f"allocation:{i}:%" for i in latest]
                cur.execute(
                    "SELECT event_key, status, last_error = 'superseded' "
                    "FROM public.allocation_email_outbox "
                    "WHERE event_key = ANY(%s) OR event_key LIKE ANY(%s)",
                    (exact_keys, prefixes),
                )
                for key, status, stale in cur.fetchall():
                    parts = str(key or "").split(":")
                    if len(parts) >= 2 and parts[1].isdigit():
                        hid = int(parts[1])
                        if hid in latest:
                            result[latest[hid]] = "superseded" if stale else status
    except Exception as exc:
        log.error("Allocation email status unavailable error=%s", type(exc).__name__)
    return result


def _recovery_waiting(cur, pid):
    """Load current waiting_list entry for pid if the table exists."""
    cur.execute("SELECT to_regclass('public.waiting_list')")
    row = cur.fetchone()
    if not row or not row[0]:
        return None
    cur.execute(
        "SELECT allotted_males, allotted_females, remaining_males, remaining_females, status "
        "FROM public.waiting_list WHERE payment_id = %s",
        (pid,),
    )
    w = cur.fetchone()
    if not w:
        return None
    return {
        "allotted_males": int(w[0] or 0),
        "allotted_females": int(w[1] or 0),
        "remaining_males": int(w[2] or 0),
        "remaining_females": int(w[3] or 0),
        "status": w[4],
    }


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
            JOIN members m ON m."Email" = bed.pid
            GROUP BY 1, 2
        )
        SELECT lead."Name", lead."Team Name", lead."Email",
               (SELECT sum("Total Males") FROM members),
               (SELECT sum("Total Females") FROM members),
               o."Hostel Name", o."Room Number", o.beds,
               r."Hostel Type", r."Password"
        FROM members lead
        LEFT JOIN occupied o ON TRUE
        LEFT JOIN public.rooms r
          ON r."Hostel Name" = o."Hostel Name" AND r."Room Number" = o."Room Number"
        WHERE lead.pid = %s
        ORDER BY 6 NULLS LAST, 7 NULLS LAST
        """,
        (pid, pid, pid),
    )
    rows = cur.fetchall()
    if not rows:
        return None, []
    name, team, email, males, females = rows[0][:5]
    room_rows = [r for r in rows if r[5] is not None and r[6] is not None]
    room_rows.sort(key=lambda r: (r[5], room_sort_key(r[6])))
    return (
        dict(payment_id=pid, name=name, team=team, email=email, males=males, females=females),
        [dict(hostel=r[5], room=room_id(r[6]), mine=r[7], type=r[8], password=r[9]) for r in room_rows],
    )


def recover(get_conn, after_id=0):
    """Claim only explicit missed inserts. Never modify or backfill historical audit rows."""
    if not enabled():
        return 0
    recovered = []
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT h.id, h.payment_id, m.key,
                   NOT EXISTS (SELECT 1 FROM public.allotment_history newer
                               WHERE newer.payment_id = h.payment_id AND newer.id > h.id) AS is_latest
            FROM public.app_settings m
            JOIN public.allotment_history h
              ON m.key = 'allocation_email_due:' || h.id AND m.value = h.payment_id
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
                        wait_entry = _recovery_waiting(cur, pid) if booking else None
                        has_waiting = bool(wait_entry and (wait_entry["remaining_males"] > 0 or wait_entry["remaining_females"] > 0))
                        if booking and (rooms or has_waiting):
                            sig = None
                            if wait_entry is not None:
                                import waiting_list
                                sig = waiting_list.state_signature(booking, rooms, wait_entry)
                            if enqueue(cur, booking, rooms, i, waiting=wait_entry, state_sig=sig):
                                if sig and wait_entry is not None:
                                    import waiting_list
                                    waiting_list.mark_email_signature(cur, pid, sig)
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

    subject, text_body, html_body = render_email(snapshot, include_passwords=True, test_mode=test_mode, recipient=recipient)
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
    parts = str(event_key or "").split(":")
    if len(parts) < 2 or parts[0] != "allocation" or not parts[1].isdigit():
        raise Superseded()
    history_id = int(parts[1])
    cur.execute(
        """
        SELECT 1 FROM public.allocation_email_outbox q
        WHERE q.event_key = %s AND q.payment_id = %s AND q.status = 'sending' AND q.attempts = %s
          AND (SELECT max(id) FROM public.allotment_history WHERE payment_id = q.payment_id) = %s
          AND (
              EXISTS (SELECT 1 FROM public.allotment_logs l WHERE l.payment_id = q.payment_id)
              OR (
                  to_regclass('public.waiting_list') IS NOT NULL
                  AND EXISTS (SELECT 1 FROM public.waiting_list w WHERE w.payment_id = q.payment_id)
              )
          )
        """,
        (event_key, pid, attempt, history_id),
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
                    wait_entry = _recovery_waiting(cur, pid) if booking else None
                    has_waiting = bool(wait_entry and (wait_entry["remaining_males"] > 0 or wait_entry["remaining_females"] > 0))
                    if not booking or (not rooms and not has_waiting):
                        raise Superseded()
                    snapshot = build_snapshot(booking, rooms, waiting=wait_entry)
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


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    os.environ["EMAIL_WORKER"] = "standalone"
    run_forever()
