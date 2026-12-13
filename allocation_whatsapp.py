"""Durable, asynchronous WhatsApp allotment notices using Meta Cloud API (with provider adapter)."""

import json
from room_ids import room_id, room_sort_key
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager


log = logging.getLogger(__name__)
_worker_lock = threading.Lock()
_worker_running = False
MAX_ATTEMPTS = 8

# Meta WhatsApp Business Cloud API documented error code classification
# Permanent recipient/number/opt-out failures -> do not retry
PERMANENT_ERROR_CODES = frozenset({
    131009,  # Parameter value is not valid
    131021,  # Recipient cannot be the sender
    131026,  # Message undeliverable / number not on WhatsApp
    131030,  # Recipient phone number not in allowed list
    131047,  # Re-engagement message error
    131050,  # User opted out
    131051,  # Unsupported message type
    133010,  # Account not registered
    368,     # Blocked for policy violations
})

# Auth, permission, or template configuration failures -> pause sending globally
CONFIG_PAUSE_ERROR_CODES = frozenset({
    10,      # Permission denied
    190,     # Invalid or expired OAuth access token
    200,     # Permission error
    132000,  # Number of parameters does not match template
    132001,  # Template name does not exist in translation
    132005,  # Template hydrated text too long
    132007,  # Template format character policy violated
    132012,  # Template parameter format mismatch
    132015,  # Template is paused
    132016,  # Template is disabled
    132068,  # Flow is blocked
    132069,  # Flow is throttled/disabled
})

# Temporary rate-limit or transient platform failures -> retry with backoff
TEMPORARY_ERROR_CODES = frozenset({
    1,       # API Unknown transient error
    2,       # API Service temporary unavailable
    4,       # API Too Many Calls
    17,      # API User Too Many Calls
    80007,   # Rate limit issues
    130429,  # Rate limit hit
    131016,  # Service unavailable
    131048,  # Spam rate limit hit
    131056,  # Pair rate limit hit
})


def configured():
    if os.environ.get("WHATSAPP_ENABLED", "false").strip().lower() not in ("1", "true", "yes"):
        return False
    provider = os.environ.get("WHATSAPP_PROVIDER", "meta").strip().lower()
    if provider == "meta":
        return bool(
            os.environ.get("WHATSAPP_ACCESS_TOKEN")
            and os.environ.get("WHATSAPP_PHONE_NUMBER_ID")
            and os.environ.get("WHATSAPP_TEMPLATE_NAME")
        )
    return bool(provider in _PROVIDERS and os.environ.get("WHATSAPP_TEMPLATE_NAME"))


def include_passwords():
    return os.environ.get("WHATSAPP_INCLUDE_PASSWORDS", "false").strip().lower() in ("1", "true", "yes")


def _one_line(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_phone(raw):
    """Normalize valid Indian (+91) or international E.164 phone numbers.

    Returns E.164 string like '+919876543210' or '+14155552671', or None if invalid/ambiguous.
    Never guesses missing country codes for ambiguous non-Indian numbers.
    """
    s = str(raw or "").strip()
    if not s:
        return None
    # Reject letters/alphabetic garbage
    if re.search(r"[A-Za-z]", s):
        return None
    cleaned = re.sub(r"[\s\-\(\)\.]+", "", s)
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]

    if cleaned.startswith("+"):
        digits = cleaned[1:]
        if re.fullmatch(r"[1-9][0-9]{7,14}", digits):
            return "+" + digits
        return None

    # Must be digits only if no leading '+'
    if not re.fullmatch(r"[0-9]+", cleaned):
        return None

    # Valid Indian mobile numbers:
    # 1) 10 digits starting 6-9 -> +91XXXXXXXXXX
    if re.fullmatch(r"[6-9][0-9]{9}", cleaned):
        return "+91" + cleaned
    # 2) Leading 0 + 10 digits starting 6-9 -> +91XXXXXXXXXX
    if re.fullmatch(r"0[6-9][0-9]{9}", cleaned):
        return "+91" + cleaned[1:]
    # 3) 91 + 10 digits starting 6-9 -> +91XXXXXXXXXX
    if re.fullmatch(r"91[6-9][0-9]{9}", cleaned):
        return "+" + cleaned

    # Ambiguous (no '+', not a recognized Indian mobile pattern) -> do not guess
    return None


def eligible(booking):
    if not configured():
        return False
    if os.environ.get("WHATSAPP_REQUIRE_OPT_IN", "false").strip().lower() in ("1", "true", "yes"):
        opt_in = booking.get("whatsapp_opt_in")
        if opt_in is not None and str(opt_in).strip().lower() not in ("1", "true", "yes"):
            return False
    return normalize_phone(booking.get("phone")) is not None


def _format_rooms_summary(rooms, show_passwords):
    by_hostel = {}
    for room in rooms or []:
        hostel = _one_line(room.get("hostel"))
        beds = int(room.get("mine") or 0)
        part = f"Room {room.get('room')} ({beds} {'bed' if beds == 1 else 'beds'})"
        if show_passwords and room.get("password"):
            part += f" [Pwd: {_one_line(room.get('password'))}]"
        by_hostel.setdefault(hostel, []).append(part)
    parts = [f"{hostel}: {', '.join(items)}" for hostel, items in by_hostel.items()]
    return " | ".join(parts) if parts else "Assigned at desk"


def build_payload(booking, rooms):
    leader = _one_line(booking.get("name")) or "Team Lead"
    group = _one_line(booking.get("team")) or leader
    pid = _one_line(booking.get("payment_id"))
    males = int(booking.get("males") or 0)
    females = int(booking.get("females") or 0)
    show_pwds = include_passwords()
    rooms_summary = _format_rooms_summary(rooms, show_pwds)
    checkin_note = _one_line(
        os.environ.get(
            "WHATSAPP_CHECKIN_INSTRUCTIONS",
            "Show this message or your Payment ID at the hostel gate for check-in.",
        )
    )
    template_name = os.environ.get("WHATSAPP_TEMPLATE_NAME", "hospi_allotment").strip()
    lang_code = os.environ.get("WHATSAPP_TEMPLATE_LANG", "en").strip() or "en"
    body_params = [
        leader,
        group,
        pid,
        f"{males} boys, {females} girls",
        rooms_summary,
        checkin_note,
    ]
    return template_name, {
        "template_name": template_name,
        "language": lang_code,
        "parameters": body_params,
        "include_passwords": show_pwds,
        "payment_id": pid,
    }


class WhatsAppDeliveryError(Exception):
    def __init__(self, category, detail, http_status=None, error_code=None):
        super().__init__(detail)
        self.category = category  # "permanent", "config_pause", or "temporary"
        self.detail = detail
        self.http_status = http_status
        self.error_code = error_code


class MetaCloudWhatsAppProvider:
    """Official Meta WhatsApp Business Cloud API provider."""

    def send_template(self, recipient_e164, payload_dict, event_key):
        token = os.environ["WHATSAPP_ACCESS_TOKEN"].strip()
        phone_id = os.environ["WHATSAPP_PHONE_NUMBER_ID"].strip()
        api_ver = os.environ.get("WHATSAPP_API_VERSION", "v21.0").strip() or "v21.0"
        url = f"https://graph.facebook.com/{api_ver}/{phone_id}/messages"
        body_obj = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient_e164.lstrip("+"),
            "type": "template",
            "template": {
                "name": payload_dict["template_name"],
                "language": {"code": payload_dict.get("language") or "en"},
                "components": [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": str(v)}
                            for v in (payload_dict.get("parameters") or [])
                        ],
                    }
                ],
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body_obj).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw) if raw else {}
                msgs = data.get("messages") or []
                return str(msgs[0].get("id")) if msgs and isinstance(msgs[0], dict) and msgs[0].get("id") else None
        except urllib.error.HTTPError as exc:
            raw_err = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            err_code = None
            try:
                err_obj = (json.loads(raw_err) or {}).get("error") or {}
                if err_obj.get("code") is not None:
                    err_code = int(err_obj["code"])
            except Exception:
                pass
            if err_code in CONFIG_PAUSE_ERROR_CODES or exc.code in (401, 403):
                raise WhatsAppDeliveryError("config_pause", f"HTTP {exc.code} code={err_code}", exc.code, err_code)
            if err_code in TEMPORARY_ERROR_CODES or exc.code in (429, 500, 502, 503, 504):
                raise WhatsAppDeliveryError("temporary", f"HTTP {exc.code} code={err_code}", exc.code, err_code)
            if err_code in PERMANENT_ERROR_CODES or exc.code in (400, 404, 422):
                raise WhatsAppDeliveryError("permanent", f"HTTP {exc.code} code={err_code}", exc.code, err_code)
            raise WhatsAppDeliveryError("temporary", f"HTTP {exc.code} code={err_code}", exc.code, err_code)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WhatsAppDeliveryError("temporary", type(exc).__name__)


_PROVIDERS = {
    "meta": MetaCloudWhatsAppProvider(),
}


def get_provider():
    name = os.environ.get("WHATSAPP_PROVIDER", "meta").strip().lower()
    if name not in _PROVIDERS:
        raise WhatsAppDeliveryError("config_pause", f"Unknown WHATSAPP_PROVIDER '{name}'")
    return _PROVIDERS[name]


@contextmanager
def _bounded_savepoint(cur):
    with cur.connection.transaction():
        cur.execute("SELECT current_setting('statement_timeout'), current_setting('lock_timeout')")
        statement, lock = cur.fetchone()
        cur.execute("SET LOCAL statement_timeout = '250ms'")
        cur.execute("SET LOCAL lock_timeout = '50ms'")
        yield
        cur.execute(
            "SELECT set_config('statement_timeout', %s, true), set_config('lock_timeout', %s, true)",
            (statement, lock),
        )


def enqueue(cur, booking, rooms, history_id):
    if not configured():
        return False
    recipient = normalize_phone(booking.get("phone"))
    if not recipient:
        return False
    template_name, payload_dict = build_payload(booking, rooms)
    cur.execute(
        "INSERT INTO public.allocation_whatsapp_outbox "
        "(event_key, payment_id, recipient, template_name, payload_json) VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT (event_key) DO NOTHING",
        (f"whatsapp:{history_id}", booking["payment_id"], recipient, template_name, json.dumps(payload_dict)),
    )
    return True


def enqueue_safely(cur, booking, rooms, history_id):
    if not configured():
        return
    if not eligible(booking):
        log.warning("Allocation WhatsApp skipped event=%s invalid or missing phone", history_id)
        return
    try:
        with _bounded_savepoint(cur):
            enqueue(cur, booking, rooms, history_id)
    except Exception as exc:
        try:
            with _bounded_savepoint(cur):
                cur.execute(
                    "INSERT INTO public.app_settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                    (f"allocation_whatsapp_due:{history_id}", booking["payment_id"]),
                )
        except Exception as marker_error:
            log.critical(
                "Allocation WhatsApp intent unavailable event=%s queue_error=%s marker_error=%s",
                history_id, type(exc).__name__, type(marker_error).__name__,
            )
        else:
            log.error("Allocation WhatsApp enqueue recovery pending event=%s error=%s", history_id, type(exc).__name__)


def statuses(cur, roots):
    result = {}
    try:
        with _bounded_savepoint(cur):
            cur.execute(
                """
                SELECT DISTINCT ON (h.payment_id) h.payment_id, h.id, m.key IS NOT NULL
                FROM public.allotment_history h
                LEFT JOIN public.app_settings m
                  ON m.key = 'allocation_whatsapp_due:' || h.id AND m.value = h.payment_id
                WHERE h.payment_id = ANY(%s)
                ORDER BY h.payment_id, h.id DESC
                """,
                (roots,),
            )
            latest = {}
            for pid, i, due in cur.fetchall():
                latest[f"whatsapp:{i}"] = pid
                if due:
                    result[pid] = "recovery"
        if latest:
            with _bounded_savepoint(cur):
                cur.execute(
                    "SELECT event_key, status, last_error = 'superseded' "
                    "FROM public.allocation_whatsapp_outbox WHERE event_key = ANY(%s)",
                    (list(latest),),
                )
                for key, status, stale in cur.fetchall():
                    result[latest[key]] = "superseded" if stale else status
    except Exception as exc:
        log.error("Allocation WhatsApp status unavailable error=%s", type(exc).__name__)
    return result


def _recovery_snapshot(cur, pid):
    """Read committed registration + room allocation snapshot purely from PostgreSQL."""
    cur.execute(
        """
        WITH members AS (
            SELECT "Payment ID" AS pid, "Name", "Team Name", "Phone", "Email",
                   "Total Males", "Total Females"
            FROM public.registrations
            WHERE ("Payment ID" = %s AND "Merged Into" IS NULL) OR "Merged Into" = %s
        ), occupied AS (
            SELECT a."Hostel Name", a."Room Number", count(*) AS beds
            FROM public.allocations a
            CROSS JOIN LATERAL unnest(ARRAY[a."Mem 1", a."Mem 2", a."Mem 3", a."Mem 4", a."Mem 5"]) AS bed(pid)
            JOIN members m ON m."Email" = bed.pid
            GROUP BY 1, 2
        )
        SELECT lead."Name", lead."Team Name", lead."Phone",
               (SELECT sum("Total Males") FROM members),
               (SELECT sum("Total Females") FROM members),
               o."Hostel Name", o."Room Number", o.beds, r."Password"
        FROM members lead
        CROSS JOIN occupied o
        JOIN public.rooms r ON r."Hostel Name" = o."Hostel Name" AND r."Room Number" = o."Room Number"
        WHERE lead.pid = %s
        ORDER BY 6, 7
        """,
        (pid, pid, pid),
    )
    rows = sorted(cur.fetchall(), key=lambda r: (r[5], room_sort_key(r[6])))
    if not rows:
        return None, []
    name, team, phone, males, females = rows[0][:5]
    return (
        dict(payment_id=pid, name=name, team=team, phone=phone, males=males, females=females),
        [dict(hostel=r[5], room=room_id(r[6]), mine=r[7], password=r[8]) for r in rows],
    )


def recover(get_conn, after_id=0):
    """Recover explicit missed WhatsApp outbox inserts from app_settings markers."""
    if not configured():
        return 0
    recovered = []
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT h.id, h.payment_id, m.key, l.payment_id IS NOT NULL
            FROM public.app_settings m
            JOIN public.allotment_history h
              ON m.key = 'allocation_whatsapp_due:' || h.id AND m.value = h.payment_id
            LEFT JOIN public.allotment_logs l ON l.payment_id = h.payment_id
              AND NOT EXISTS (
                  SELECT 1 FROM public.allotment_history newer
                  WHERE newer.payment_id = h.payment_id AND newer.id > h.id
              )
            WHERE starts_with(m.key, 'allocation_whatsapp_due:') AND h.id > %s
            ORDER BY h.id
            LIMIT 50
            FOR UPDATE OF m SKIP LOCKED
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
                            if not enqueue(cur, booking, rooms, i):
                                log.warning("Allocation WhatsApp recovery invalid phone event=%s", i)
                            else:
                                recovered.append(i)
                    cur.execute("DELETE FROM public.app_settings WHERE key = %s", (key,))
            except Exception as exc:
                log.error("Allocation WhatsApp recovery failed event=%s error=%s", i, type(exc).__name__)
    for event in recovered:
        log.info("Allocation WhatsApp recovered event=%s", event)
    return batch[-1][0] if len(batch) == 50 else 0


class Superseded(Exception):
    pass


def _rate():
    rate = float(os.environ.get("WHATSAPP_MAX_PER_SECOND", "5"))
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("Invalid WHATSAPP_MAX_PER_SECOND")
    return rate


def _claim(get_conn):
    interval = 1.0 / _rate()
    with get_conn() as conn, conn.cursor() as cur:
        # Respect global auth/template pause window
        cur.execute(
            "SELECT value::double precision - extract(epoch FROM clock_timestamp()) "
            "FROM public.app_settings WHERE key = 'allocation_whatsapp_paused_until'"
        )
        prow = cur.fetchone()
        if prow and prow[0] and prow[0] > 0:
            return None, min(30.0, float(prow[0]))

        cur.execute(
            """
            SELECT id, event_key, recipient, payload_json, attempts, payment_id
            FROM public.allocation_whatsapp_outbox
            WHERE (status = 'pending' AND next_attempt_at <= NOW())
               OR (status = 'sending' AND locked_at < NOW() - INTERVAL '2 minutes')
            ORDER BY id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """
        )
        job = cur.fetchone()
        if not job:
            return None, 1.0

        cur.execute(
            """
            INSERT INTO public.app_settings AS gate (key, value)
            VALUES ('allocation_whatsapp_next_send', (extract(epoch FROM clock_timestamp()) + %s)::text)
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
                "FROM public.app_settings WHERE key = 'allocation_whatsapp_next_send'"
            )
            return None, max(0.01, min(1.0, cur.fetchone()[0]))

        cur.execute(
            "UPDATE public.allocation_whatsapp_outbox "
            "SET status = 'sending', locked_at = NOW(), attempts = attempts + 1, updated_at = NOW() "
            "WHERE id = %s",
            (job[0],),
        )
        return job, 0


def _current(cur, event_key, pid, attempt):
    cur.execute(
        """
        SELECT 1
        FROM public.allocation_whatsapp_outbox q
        JOIN public.allotment_logs l ON l.payment_id = q.payment_id
        WHERE q.event_key = %s
          AND q.payment_id = %s
          AND q.status = 'sending'
          AND q.attempts = %s
          AND q.event_key = 'whatsapp:' || (
              SELECT max(id) FROM public.allotment_history WHERE payment_id = q.payment_id
          )::text
        """,
        (event_key, pid, attempt),
    )
    if not cur.fetchone():
        raise Superseded()


def _deliver(get_conn, job):
    job_id, key, recipient, payload_json, previous, pid = job
    attempt = previous + 1
    payload_dict = json.loads(payload_json)

    def check_current():
        with get_conn() as conn, conn.cursor() as cur:
            _current(cur, key, pid, attempt)

    delay = 0
    provider_msg_id = None
    pause_sec = 0
    try:
        check_current()
        provider_msg_id = get_provider().send_template(recipient, payload_dict, key)
    except Superseded:
        status, error = "failed", "superseded"
        log.info("Allocation WhatsApp superseded event=%s", key)
    except WhatsAppDeliveryError as exc:
        error = exc.detail[:200]
        if exc.category == "permanent":
            status = "failed"
            log.warning("Allocation WhatsApp permanent failure event=%s error=%s", key, error)
        elif exc.category == "config_pause":
            # Pause sending globally without discarding queued jobs or hammering every recipient
            status = "pending"
            pause_sec = int(os.environ.get("WHATSAPP_CONFIG_PAUSE_SECONDS", "300"))
            delay = pause_sec
            log.critical("Allocation WhatsApp paused (%ds) due to auth/template error event=%s error=%s", pause_sec, key, error)
        else:
            status = "failed" if attempt >= MAX_ATTEMPTS else "pending"
            delay = min(15 * 2 ** min(previous, 7), 1800) if status == "pending" else 0
            log.warning("Allocation WhatsApp temporary failure event=%s attempt=%d status=%s retry_s=%d error=%s",
                        key, attempt, status, delay, error)
    except Exception as exc:
        error = type(exc).__name__
        status = "failed" if attempt >= MAX_ATTEMPTS else "pending"
        delay = min(15 * 2 ** min(previous, 7), 1800) if status == "pending" else 0
        log.warning("Allocation WhatsApp error event=%s attempt=%d status=%s error=%s", key, attempt, status, error)
    else:
        status, error = "sent", None
        log.info("Allocation WhatsApp sent event=%s attempt=%d", key, attempt)

    with get_conn() as conn, conn.cursor() as cur:
        if pause_sec > 0:
            cur.execute(
                """
                INSERT INTO public.app_settings (key, value)
                VALUES ('allocation_whatsapp_paused_until', (extract(epoch FROM clock_timestamp()) + %s)::text)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                """,
                (pause_sec,),
            )
        cur.execute(
            """
            UPDATE public.allocation_whatsapp_outbox
            SET status = %s,
                locked_at = NULL,
                updated_at = NOW(),
                last_error = %s,
                provider_message_id = COALESCE(%s, provider_message_id),
                sent_at = CASE WHEN %s THEN NOW() ELSE NULL END,
                next_attempt_at = NOW() + %s * INTERVAL '1 second'
            WHERE id = %s AND status = 'sending' AND attempts = %s
            """,
            (status, error, provider_msg_id, status == "sent", delay, job_id, attempt),
        )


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
        raise RuntimeError("Configure WhatsApp provider credentials and DATABASE_URL")
    next_recovery = 0
    after_id = 0
    while True:
        if time.monotonic() >= next_recovery:
            try:
                after_id = recover(get_conn, after_id)
            except Exception as exc:
                log.error("Allocation WhatsApp recovery unavailable error=%s", type(exc).__name__)
            next_recovery = time.monotonic() + 5
        try:
            job, wait = _claim(get_conn)
            if job:
                _deliver(get_conn, job)
                continue
        except Exception as exc:
            log.error("Allocation WhatsApp worker poll failed error=%s", type(exc).__name__)
            wait = 5
        time.sleep(wait)


def start_embedded_worker():
    """Start once at web process initialization. Requests never start or wake it."""
    global _worker_running
    worker_mode = os.environ.get("WHATSAPP_WORKER", "disabled").strip().lower()
    if not configured() or worker_mode != "embedded":
        return
    with _worker_lock:
        if _worker_running:
            return
        try:
            if not os.environ.get("DATABASE_URL"):
                raise RuntimeError("Missing database configuration")
            threading.Thread(target=run_forever, name="allocation-whatsapp-worker", daemon=True).start()
            _worker_running = True
        except Exception as exc:
            log.error("Allocation WhatsApp worker startup failed error=%s", type(exc).__name__)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    os.environ["WHATSAPP_WORKER"] = "standalone"
    run_forever()
