"""PostgreSQL authority, checkpoints and Sheets circuit breaker."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib
from room_ids import room_id, room_sort_key, room_pair_key
import json
import os
import random

from requests.exceptions import ConnectionError as HttpConnectionError, Timeout


class Paused(RuntimeError):
    pass


replaying = ContextVar("dr_replaying", default=None)


def enabled():
    return os.environ.get("DISASTER_RECOVERY_ENABLED") == "1"


@contextmanager
def transaction(get_conn):
    conn = get_conn()
    try:
        cur = conn.cursor()
        yield cur
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def state(cur, lock=""):
    cur.execute("SELECT mode, generation, coalesce(valid_until > clock_timestamp(),false), blocked, "
                "checkpoint, reason, verified_at, last_sync, changed_at, failures, successes "
                "FROM public.dr_control WHERE singleton " + lock)
    row = cur.fetchone()
    if not row:
        raise Paused("Missing disaster recovery control row.")
    return dict(zip(("mode","generation","fresh","blocked","checkpoint","reason","verified_at",
                     "last_sync","changed_at","failures","successes"), row))


def status(get_conn):
    with transaction(get_conn) as cur:
        return state(cur)


def authorize(cur, expected=None, inbound=False):
    s = state(cur, "FOR SHARE")
    if expected is not None and expected != s["generation"]:
        raise Paused("Authority changed during validation. Retry the request.")
    if s["mode"] == "NORMAL":
        return
    if not inbound and s["mode"] == "DATABASE_ONLY" and s["fresh"]:
        cur.execute("SELECT set_config('hospi.dr_generation',%s,true)", (str(s["generation"]),))
        return
    raise Paused("Allotment paused. " + s["reason"])


def transition(cur, mode, reason, checkpoint="probe"):
    cur.execute("UPDATE public.dr_control SET mode=%s, generation=generation+1, reason=%s, "
                "checkpoint=%s, changed_at=clock_timestamp(), successes=0 WHERE singleton "
                "RETURNING generation", (mode, reason, checkpoint))
    generation = cur.fetchone()[0]
    cur.execute("INSERT INTO public.dr_history(generation,mode,reason) VALUES (%s,%s,%s)",
                (generation,mode,reason))
    return generation


def classification(exc):
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    detail = str(exc).lower()
    if code == 429 or (code == 403 and any(k in detail for k in ("quota","ratelimit","rate limit"))):
        return "quota"
    if code in (401,403,404) or isinstance(exc, (PermissionError, FileNotFoundError)) or type(exc).__name__ in ("RefreshError","SpreadsheetNotFound","MalformedError"):
        return "configuration"
    if code in (500,502,503,504) or isinstance(exc, (HttpConnectionError, Timeout, TimeoutError)):
        return "unavailable"
    return None


def failed(get_conn, exc, generation):
    kind = classification(exc)
    if not kind:
        return
    with transaction(get_conn) as cur:
        fence_writers(cur)
        s = state(cur, "FOR UPDATE")
        if s["generation"] != generation or s["mode"] == "MANUAL_SHEETS":
            return
        n = s["failures"] + 1
        delay = random.uniform(0.8, 1.2) * min(300, 5 * 2**min(n-1,6))
        permanent = kind == "configuration"
        cur.execute("UPDATE public.dr_control SET failures=%s, successes=0, blocked=%s, "
                    "next_probe=clock_timestamp()+%s * interval '1 second' WHERE singleton",
                    (n, permanent, delay))
        if s["mode"] == "NORMAL" and (permanent or n >= max(1,int(os.getenv("DR_FAILURE_THRESHOLD","3")))):
            mode = "DATABASE_ONLY" if s["fresh"] and not permanent else "RECOVERING"
            transition(cur, mode, "Sheets " + kind)


def save(cur, kind, snapshot):
    cur.execute("INSERT INTO public.dr_baseline(kind,snapshot) VALUES (%s,%s::jsonb) "
                "ON CONFLICT(kind) DO UPDATE SET snapshot=excluded.snapshot "
                "WHERE dr_baseline.snapshot IS DISTINCT FROM excluded.snapshot", (kind,json.dumps(snapshot)))


def baseline(cur, kind):
    cur.execute("SELECT snapshot FROM public.dr_baseline WHERE kind=%s", (kind,))
    row = cur.fetchone()
    return (normalize_allocation_image(row[0]) if kind == "allocations" else row[0]) if row else None


def digest(rows):
    return hashlib.sha256(json.dumps(rows,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def rooms_digest(records):
    fields = ("Hostel Type","Type","Capacity","Beds","Bed","Lock Put","Cleaning","Password","Room Password")
    return digest(sorted([r["Hostel Name"],room_id(r["Room Number"]),*[str(r.get(f,"")).strip() for f in fields]]
                         for r in records))


def verify_rooms(cur, records, errors):
    cur.execute('SELECT "Hostel Name","Room Number" FROM Rooms')
    keys = {(h, room_id(n)) for h, n in cur.fetchall()}
    observed = {(r["Hostel Name"],room_id(r["Room Number"])) for r in records}
    complete = bool(keys and keys == observed and not errors and len(records) == len(keys))
    lifetime = max(1,min(3600,int(os.getenv("DR_INVENTORY_TTL_SECONDS","300"))))
    if complete:
        save(cur,"rooms",rooms_digest(records))
    cur.execute("UPDATE public.dr_control SET verified_at=CASE WHEN %s THEN clock_timestamp() END,"
                "valid_until=CASE WHEN %s THEN clock_timestamp()+%s * interval '1 second' END,"
                "failures=0 WHERE singleton AND mode='NORMAL'", (complete,complete,lifetime))


def allocation_image(records):
    return normalize_allocation_image([[h, n, *members] for (h,n),members in records.items() if members])


def normalize_allocation_image(rows):
    """Read historical integer room snapshots as strings without rewriting history."""
    return sorted([[h, room_id(n), *members] for h, n, *members in (rows or [])], key=room_pair_key)


def conflict(cur, generation, kind, base, observed, desired):
    cur.execute("INSERT INTO public.dr_conflicts(generation,kind,baseline,observed,desired) "
                "VALUES (%s,%s,%s::jsonb,%s::jsonb,%s::jsonb) ON CONFLICT DO NOTHING",
                (generation,kind,json.dumps(base),json.dumps(observed),json.dumps(desired)))
    cur.execute("UPDATE public.dr_control SET checkpoint='conflict',reason=%s WHERE singleton",
                ("Review " + kind + " before retrying recovery.",))


def fence_writers(cur):
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('hospi_dr_io'))")


def sheet_writer(fn):
    @wraps(fn)
    def guarded(get_conn, *args, **kwargs):
        if not enabled():
            return fn(get_conn, *args, **kwargs)
        with transaction(get_conn) as cur:
            # Only a synchronization worker holds this lock over network I/O.
            # Use try-lock so waiters do not exhaust the allocation connection pool.
            cur.execute("SELECT pg_try_advisory_xact_lock(hashtext('hospi_dr_io'))")
            if not cur.fetchone()[0]:
                raise Paused("Another spreadsheet writer is active.")
            s = state(cur)
            if s["mode"] != "NORMAL" and not (
                s["mode"] == "RECOVERING" and s["generation"] == replaying.get()
            ):
                raise Paused("Spreadsheet writes suspended during " + s["mode"])
            return fn(get_conn, *args, **kwargs)
    return guarded

def merge_allocations(base, database, sheet, confirmed, prefer=None):
    """Compare bed counts by participant and room; preserve an unfinished cut."""
    def by_person(rows):
        result = defaultdict(Counter)
        for hostel, number, *members in normalize_allocation_image(rows):
            for pid in members:
                result[pid][(hostel,number)] += 1
        return result
    previous, local, remote = map(by_person,(base,database,sheet))
    rooms = defaultdict(list)
    for pid in sorted(previous.keys() | local.keys() | remote.keys()):
        before, db, edited = previous[pid], local[pid], remote[pid]
        if not edited and before and not set(before).issubset(confirmed):
            edited = before
        if edited == before or edited == db:
            chosen = db
        elif db == before:
            chosen = edited
        elif prefer in ("database","worksheet"):
            chosen = db if prefer == "database" else edited
        else:
            raise ValueError("Concurrent room assignments for " + pid)
        for room, count in chosen.items():
            rooms[room].extend([pid] * count)
    if any(len(members)>5 for members in rooms.values()):
        raise ValueError("Merged allocation exceeds room slots")
    return [[h,n,*members] for (h,n),members in sorted(rooms.items(), key=lambda item: room_pair_key(item[0]))]


def group_errors(cur):
    # A merged group's beds can be recorded under either the member or leader.
    # Aggregate each physical bed once before comparing to registered counts.
    cur.execute("""
        WITH beds AS (
          SELECT coalesce(nullif(r."Merged Into",''),r."Payment ID") AS leader,
                 count(*) FILTER (WHERE room."Hostel Type"='Boys') AS boys,
                 count(*) FILTER (WHERE room."Hostel Type"='Girls') AS girls
          FROM allocations a JOIN rooms room USING ("Hostel Name","Room Number")
          CROSS JOIN LATERAL unnest(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"]) AS member(pid)
          JOIN registrations r ON r."Email"=member.pid GROUP BY 1
        ), groups AS (
          SELECT coalesce(nullif("Merged Into",''),"Payment ID") AS leader,
                 sum("Total Males") AS boys,sum("Total Females") AS girls
          FROM registrations GROUP BY 1
        )
        SELECT b.leader FROM beds b JOIN groups g USING (leader)
        WHERE (b.boys,b.girls) IS DISTINCT FROM (g.boys,g.girls) ORDER BY b.leader
    """)
    return [r[0] for r in cur.fetchall()]
