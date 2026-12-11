"""Durable request coordination. No allocation algorithm or external service calls."""
import hashlib
import json
import time
import uuid
from functools import wraps

import psycopg
from flask import g, jsonify, make_response, request


def owner(identity):
    return json.dumps({k: identity.get(k) for k in ("role", "username", "counter_id")}, sort_keys=True)


def canonical(endpoint, body, normalize):
    if not isinstance(body, dict):
        raise ValueError("A JSON object is required")
    # Desk QR wrappers canonicalize to the same Payment ID. Android's full
    # allocation document is bound conservatively; list order remains meaningful.
    value = {"payment_id": normalize(body.get("payment_id", ""))} if endpoint == "scan" else body
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest(), value


def lock(cur, key):
    cur.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, 7319))", (key,))
    return cur.fetchone()[0]


def unlock(cur, key):
    cur.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 7319))", (key,))


def fence(cur):
    op = getattr(g, "allocation_operation", None)
    if not op:
        return
    cur.execute("SELECT state, generation FROM public.allocation_requests WHERE request_id=%s FOR UPDATE", (op["id"],))
    state, generation = cur.fetchone()
    if state != "PROCESSING" or generation != op["generation"]:
        raise RuntimeError("Allocation request was fenced; check its status")


def without_secrets(value):
    if isinstance(value, list):
        return [without_secrets(v) for v in value]
    if isinstance(value, dict):
        return {k: without_secrets(v) for k, v in value.items()
                if k not in ("password", "email", "phone", "occupants", "members", "merged_members")}
    return value


def commit_result(cur, result, payment_id):
    op = getattr(g, "allocation_operation", None)
    if not op:
        return
    snapshot = {"ok": result.get("ok", True), "already": bool(result.get("already")),
                "allotted": bool(result.get("rooms")),
                "lookup_payment_id": result.get("lookup_payment_id"), "booking": {"payment_id": payment_id},
                "rooms": [{k: room.get(k) for k in ("hostel", "room", "mine")} for room in result.get("rooms", [])]}
    cur.execute("UPDATE public.allocation_requests SET state='COMMITTED', payment_id=%s, "
                "result=%s::jsonb, updated_at=NOW() WHERE request_id=%s AND generation=%s AND state='PROCESSING'",
                (payment_id, json.dumps(snapshot, default=str), op["id"], op["generation"]))
    if cur.rowcount != 1:
        raise RuntimeError("Allocation receipt fence lost")


def coordinated(connect, identity, normalize, hydrate):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            recovery_started = time.perf_counter()
            key = request.headers.get("X-Request-ID")
            if request.endpoint == "app_lookup" and not (request.get_json(silent=True) or {}).get("display_intent"):
                return fn(*args, **kwargs)
            if request.method == "OPTIONS" or not key:
                return fn(*args, **kwargs)  # Older Android clients retain their contract.
            try:
                if request.endpoint == "scan":
                    key = str(uuid.UUID(key))
                elif not key or len(key) > 200:
                    raise ValueError("Invalid request ID")
                fingerprint, payload = canonical(request.endpoint, request.get_json(silent=True), normalize)
            except (ValueError, TypeError, AttributeError):
                return jsonify(ok=False, error="Use a UUID request ID and a JSON allocation payload."), 400
            who = identity()
            if not who or who.get("role") not in ("admin", "operator"):
                return jsonify(ok=False, error="Counter authorization required."), 403
            # Dedicated session: never return a session advisory lock to a pool.
            try:
                guard_context = connect()
            except psycopg.errors.UndefinedTable:
                return jsonify(ok=False, retryable=False,
                               error="Network recovery is not configured. Apply the recovery database migration before using request recovery."), 503
            with guard_context as guard:
                guard.autocommit = True
                with guard.cursor() as cur:
                    cur.execute("SELECT to_regclass('public.allocation_requests'), to_regclass('public.allocation_counter_intents')")
                    if any(value is None for value in cur.fetchone()):
                        return jsonify(ok=False, retryable=False,
                                       error="Network recovery is not configured. Apply the recovery database migration before using request recovery."), 503
                    cur.execute("SET statement_timeout='5s'")
                    if not lock(cur, key):
                        cur.execute("SELECT owner,endpoint,fingerprint FROM public.allocation_requests WHERE request_id=%s", (key,))
                        active = cur.fetchone()
                        if active and active != (owner(who), request.endpoint, fingerprint):
                            return jsonify(ok=False, error="Conflicting operator or request payload"), 409
                        return jsonify(ok=False, state="PROCESSING", safe_retry=False, request_id=key), 202
                    try:
                        with guard.transaction():
                            cur.execute("SELECT owner, endpoint, fingerprint, state, generation, result FROM "
                                        "public.allocation_requests WHERE request_id=%s FOR UPDATE", (key,))
                            row = cur.fetchone()
                            if row and (row[0] != owner(who) or row[1] != request.endpoint or row[2] != fingerprint):
                                return jsonify(ok=False, error="Request ID belongs to another operator or payload."), 409
                            if row and row[3] == "COMMITTED":
                                replay = jsonify(hydrate(cur, row[5]))
                                replay.headers["Cache-Control"] = "no-store"
                                return replay
                            cur.execute("SELECT 1 FROM public.dr_requests WHERE endpoint=%s AND request_id IN (%s,%s)",
                                        (request.endpoint, key, request.headers.get("X-Request-ID")))
                            if cur.fetchone():
                                return jsonify(ok=False, state="UNKNOWN", safe_retry=False, legacy=True,
                                               error="Pre-upgrade receipt requires organizer reconciliation."), 409
                            generation = row[4] + 1 if row else 1
                            if row:
                                cur.execute("UPDATE public.allocation_requests SET state='PROCESSING', generation=%s, "
                                            "updated_at=NOW(), failure=NULL WHERE request_id=%s", (generation, key))
                            else:
                                cur.execute("INSERT INTO public.allocation_requests "
                                            "(request_id,owner,endpoint,fingerprint,payment_id,counter_id,state,generation) "
                                            "VALUES (%s,%s,%s,%s,%s,%s,'PROCESSING',1)",
                                            (key, owner(who), request.endpoint, fingerprint,
                                             payload.get("payment_id", ""), who.get("counter_id")))
                            if (not row and who.get("counter_id") in (1, 2, 3)
                                    and not (request.get_json(silent=True) or {}).get("display_intent")):
                                cur.execute("INSERT INTO public.allocation_counter_intents(counter_id,request_id) VALUES (%s,%s) "
                                            "ON CONFLICT(counter_id) DO UPDATE SET request_id=EXCLUDED.request_id, "
                                            "revision=allocation_counter_intents.revision+1, published_version=NULL",
                                            (who["counter_id"], key))
                        g.allocation_operation = {"id": key, "generation": generation}
                        g.recovery_coord_ms = (time.perf_counter() - recovery_started) * 1000
                        response = None
                        try:
                            response = make_response(fn(*args, **kwargs))
                            response.headers["Cache-Control"] = "no-store"
                            return response
                        finally:
                            # The endpoint has closed/rolled back its allocation connection.
                            # A COMMITTED update is in the allocation transaction itself.
                            with guard.transaction():
                                cur.execute("SET LOCAL lock_timeout='250ms'")
                                cur.execute("UPDATE public.allocation_requests SET state='FAILED', updated_at=NOW(), "
                                            "failure='Request ended without an allocation commit' "
                                            "WHERE request_id=%s AND generation=%s AND state='PROCESSING'",
                                            (key, generation))
                    except psycopg.errors.UniqueViolation:
                        return jsonify(ok=False, state="UNKNOWN", safe_retry=False,
                                       error="This booking has another unresolved request. Recover that request or contact the organizer."), 409
                    finally:
                        unlock(cur, key)
        return wrapped
    return decorate


def status(connect, who, key, hydrate):
    try:
        key = str(uuid.UUID(key))
    except ValueError:
        return jsonify(error="Invalid request UUID"), 400
    with connect() as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout='5s'")
            acquired = lock(cur, key)
            try:
                with conn.transaction():
                    cur.execute("SET LOCAL lock_timeout='250ms'")
                    cur.execute("SELECT owner,state,result FROM public.allocation_requests WHERE request_id=%s" +
                                (" FOR UPDATE NOWAIT" if acquired else ""), (key,))
                    row = cur.fetchone()
                    if row and row[0] != owner(who):
                        return jsonify(error="Request belongs to another operator"), 403
                    if not row or row[1] != "COMMITTED":
                        cur.execute("SELECT 1 FROM public.dr_requests WHERE endpoint='scan' AND request_id=%s", (key,))
                        if cur.fetchone():
                            return jsonify(state="UNKNOWN", safe_retry=False, legacy=True, request_id=key)
                    if not row:
                        payment_id = request.args.get("payment_id", "").strip()
                        if acquired and payment_id:
                            fingerprint = hashlib.sha256(json.dumps({"payment_id":payment_id}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                            cur.execute("INSERT INTO public.allocation_requests "
                                        "(request_id,owner,endpoint,fingerprint,payment_id,counter_id,state,generation) "
                                        "VALUES (%s,%s,'scan',%s,%s,%s,'UNKNOWN',0)",
                                        (key, owner(who), fingerprint, payment_id, who.get("counter_id")))
                        return jsonify(state="UNKNOWN", safe_retry=bool(acquired), request_id=key)
                    state = row[1]
                    if acquired and state == "PROCESSING":
                        # Both session ownership and transaction row fence are free.
                        # A live old transaction cannot be hidden by an expired clock.
                        cur.execute("UPDATE public.allocation_requests SET state='FAILED', updated_at=NOW(), "
                                    "failure='Worker abandoned request; transaction fence recovered' WHERE request_id=%s", (key,))
                        state = "FAILED"
                    result = hydrate(cur, row[2]) if state == "COMMITTED" and row[2] else None
                    return jsonify(state=state, safe_retry=bool(acquired and state in ("FAILED", "UNKNOWN")),
                                   result=result, request_id=key)
            except psycopg.errors.UndefinedTable:
                return jsonify(ok=False, retryable=False,
                               error="Network recovery is not configured. Apply the recovery database migration before using request recovery."), 503
            except psycopg.errors.UniqueViolation:
                return jsonify(state="UNKNOWN", safe_retry=False,
                               error="This booking has another unresolved request. Contact the organizer."), 409
            except (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled):
                return jsonify(state="PROCESSING", safe_retry=False, request_id=key)
            finally:
                if acquired:
                    unlock(cur, key)
