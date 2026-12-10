"""PostgreSQL authority, checkpoints and Sheets circuit breaker."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib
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
                "checkpoint, reason, verified_at, last_sync, changed_at, failures, successes, "
                "inventory_source, coalesce(extended_until > clock_timestamp(),false), extended_until, "
                "inventory_verified_by, "
                "CASE WHEN verified_at IS NULL THEN NULL "
                "ELSE extract(epoch FROM clock_timestamp()-verified_at)::bigint END "
                "FROM public.dr_control WHERE singleton " + lock)
    row = cur.fetchone()
    if not row:
        raise Paused("Missing disaster recovery control row.")
    return dict(zip(("mode","generation","fresh","blocked","checkpoint","reason","verified_at",
                     "last_sync","changed_at","failures","successes","inventory_source",
                     "extended","extended_until","inventory_verified_by","inventory_age_seconds"), row))


def status(get_conn):
    with transaction(get_conn) as cur:
        return state(cur)


def database_allowed(s):
    return not s["blocked"] and (s["extended"] if s["inventory_source"] == "database" else s["fresh"])


def authorize(cur, expected=None, inbound=False):
    s = state(cur, "FOR SHARE")
    if expected is not None and expected != s["generation"]:
        raise Paused("Authority changed during validation. Retry the request.")
    if s["mode"] == "NORMAL":
        return
    if not inbound and s["mode"] == "DATABASE_ONLY" and database_allowed(s):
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
            if mode == "DATABASE_ONLY":
                # The verified database inventory becomes authoritative for a
                # bounded extended window. Each recovery tick re-validates it.
                cur.execute("UPDATE public.dr_control SET inventory_source='database', "
                            "extended_until=clock_timestamp()+%s * interval '1 second', "
                            "inventory_verified_by='automatic' WHERE singleton",
                            (extended_outage_seconds(),))


def save(cur, kind, snapshot):
    cur.execute("INSERT INTO public.dr_baseline(kind,snapshot) VALUES (%s,%s::jsonb) "
                "ON CONFLICT(kind) DO UPDATE SET snapshot=excluded.snapshot "
                "WHERE dr_baseline.snapshot IS DISTINCT FROM excluded.snapshot", (kind,json.dumps(snapshot)))


def baseline(cur, kind):
    cur.execute("SELECT snapshot FROM public.dr_baseline WHERE kind=%s", (kind,))
    row = cur.fetchone()
    return row[0] if row else None


def digest(rows):
    return hashlib.sha256(json.dumps(rows,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def rooms_digest(records):
    fields = ("Hostel Type","Type","Capacity","Beds","Bed","Lock Put","Cleaning","Password","Room Password")
    return digest(sorted([r["Hostel Name"],int(r["Room Number"]),*[str(r.get(f,"")).strip() for f in fields]]
                         for r in records))


def extended_outage_seconds():
    return max(300, min(86400, int(os.getenv("DR_EXTENDED_OUTAGE_SECONDS", "21600"))))


def verify_database_inventory(cur):
    """Validate the PostgreSQL inventory before extending database authority.

    Returns (ok, errors). Every check is read-only and uses the same room and
    allocation rules as the allocator, so an extension never weakens capacity,
    gender or occupancy validation.
    """
    errors = []
    cur.execute('SELECT count(*) FROM public.rooms')
    if int(cur.fetchone()[0] or 0) == 0:
        errors.append("Room inventory is empty")
    cur.execute('SELECT "Hostel Name","Room Number" FROM public.rooms '
                'GROUP BY 1,2 HAVING count(*) > 1 LIMIT 5')
    for hostel, number in cur.fetchall():
        errors.append("Duplicate room %s %s" % (hostel, number))
    cur.execute('SELECT count(*) FROM public.rooms WHERE "Hostel Type" NOT IN (\'Boys\',\'Girls\')')
    if int(cur.fetchone()[0] or 0):
        errors.append("Room with invalid hostel type")
    cur.execute('SELECT count(*) FROM public.rooms WHERE "Capacity" <= 0')
    if int(cur.fetchone()[0] or 0):
        errors.append("Room with non-positive capacity")
    cur.execute('SELECT count(*) FROM public.allocations a '
                'LEFT JOIN public.rooms r USING ("Hostel Name","Room Number") '
                'WHERE r."Hostel Name" IS NULL')
    if int(cur.fetchone()[0] or 0):
        errors.append("Allocation references a missing room")
    cur.execute('''
        SELECT count(*) FROM (
          SELECT a."Hostel Name",a."Room Number",
                 count(*) FILTER (WHERE m.pid IS NOT NULL AND m.pid <> '') AS used,
                 least(r."Capacity",coalesce(r."Bed",r."Capacity"),5) AS cap
          FROM public.allocations a JOIN public.rooms r USING ("Hostel Name","Room Number")
          CROSS JOIN LATERAL unnest(ARRAY[a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5"]) AS m(pid)
          GROUP BY 1,2,r."Capacity",r."Bed"
        ) x WHERE used > cap
    ''')
    if int(cur.fetchone()[0] or 0):
        errors.append("Room is over capacity")
    invalid = group_errors(cur)
    if invalid:
        errors.append("Incorrect registered bed totals for " + ", ".join(invalid[:5]))
    return (not errors), errors


def extend_database_authority(cur, actor, seconds=None):
    """Administrator-verified extension of database-only authority.

    Requires DATABASE_ONLY mode and a clean inventory check. Does not contact
    Google Sheets, so it works while Sheets is unreachable.
    """
    ok, errors = verify_database_inventory(cur)
    if not ok:
        return False, errors
    lifetime = max(1, min(3600, int(os.getenv("DR_INVENTORY_TTL_SECONDS", "300"))))
    window = seconds or extended_outage_seconds()
    cur.execute("UPDATE public.dr_control SET valid_until=clock_timestamp()+%s * interval '1 second', "
                "extended_until=clock_timestamp()+%s * interval '1 second', "
                "inventory_source='database', inventory_verified_by=%s, blocked=false, "
                "verified_at=clock_timestamp(), failures=0, "
                "reason='Database inventory verified by ' || %s "
                "WHERE singleton AND mode='DATABASE_ONLY'", (lifetime, window, actor, actor))
    if cur.rowcount != 1:
        return False, ["Database-only authority is not active"]
    # The rooms baseline stays at the last Sheets-verified digest. Recovery
    # compares the sheet against it, so an extension must not rewrite it.
    return True, []


def verify_rooms(cur, records, errors):
    cur.execute('SELECT "Hostel Name","Room Number" FROM Rooms')
    keys = set(cur.fetchall())
    observed = {(r["Hostel Name"],int(r["Room Number"])) for r in records}
    complete = bool(keys and keys == observed and not errors and len(records) == len(keys))
    lifetime = max(1,min(3600,int(os.getenv("DR_INVENTORY_TTL_SECONDS","300"))))
    if complete:
        save(cur,"rooms",rooms_digest(records))
    cur.execute("UPDATE public.dr_control SET verified_at=CASE WHEN %s THEN clock_timestamp() END,"
                "valid_until=CASE WHEN %s THEN clock_timestamp()+%s * interval '1 second' END,"
                "failures=0 WHERE singleton AND mode='NORMAL'", (complete,complete,lifetime))


def allocation_image(records):
    return sorted([[h,int(n),*members] for (h,n),members in records.items() if members])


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
        for hostel, number, *members in rows:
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
    return [[h,n,*members] for (h,n),members in sorted(rooms.items())]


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
          JOIN registrations r ON r."Payment ID"=member.pid GROUP BY 1
        ), groups AS (
          SELECT coalesce(nullif("Merged Into",''),"Payment ID") AS leader,
                 sum("Total Males") AS boys,sum("Total Females") AS girls
          FROM registrations GROUP BY 1
        )
        SELECT b.leader FROM beds b JOIN groups g USING (leader)
        WHERE (b.boys,b.girls) IS DISTINCT FROM (g.boys,g.girls) ORDER BY b.leader
    """)
    return [r[0] for r in cur.fetchall()]


def import_emergency_merges(cur, generation, merges):
    """Only merge metadata, in the sealed allocation import transaction."""
    if not isinstance(merges,list):
        raise ValueError("merges must be a list")
    cur.execute('SELECT "Payment ID","Merged Into" FROM registrations ORDER BY "Payment ID" FOR UPDATE')
    current = dict(cur.fetchall())
    cur.execute("SELECT census FROM dr_manual_sessions WHERE generation=%s",(generation,))
    grant = cur.fetchone()[0]
    allowed = {g[0] for g in grant["groups"]}
    seen, operations = set(), set()
    updates = []
    for merge in merges:
        if not isinstance(merge,dict): raise ValueError("Invalid merge")
        leader, members, op = merge.get("leader_payment_id"),merge.get("member_payment_ids"),merge.get("operation_id")
        if not isinstance(op,str) or not op or op in operations or leader not in allowed or current.get(leader):
            raise ValueError("Invalid merge leader or operation")
        operations.add(op)
        previous = merge.get("previous_merged_into")
        if not isinstance(members,list) or not members or not all(isinstance(m,str) for m in members) or not isinstance(previous,dict) or set(previous)!=set(members): raise ValueError("Invalid merge members")
        for member in members:
            if member == leader or member not in allowed or member in seen or (current.get(member) or None) != (previous.get(member) or None) or (previous.get(member) and previous[member] not in members):
                raise ValueError("Conflicting merge ownership")
            if member in [x[1] for x in updates] or any(parent==member and child not in members for child,parent in current.items()):
                raise ValueError("Cannot merge a leader with existing children")
            seen.add(member);current[member]=leader;updates.append((leader,member))
    cur.execute("SELECT set_config('hospi.dr_merge_import',%s,true)",(str(generation),))
    for leader,member in updates:
        cur.execute('UPDATE registrations SET "Merged Into"=%s WHERE "Payment ID"=%s',(leader,member))
    cur.execute("SELECT set_config('hospi.dr_merge_import','',true)")
