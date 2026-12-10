"""One bounded recovery batch per wake-up, using the normal Sheets outbox."""
import logging
import os
import threading

import disaster_recovery as dr
import sheets_sync as sheets

log = logging.getLogger(__name__)


def _snapshot(ss):
    rooms = sheets.read_room_records(ss, use_cache=False)
    ws = sheets._alloc_worksheet(ss)
    if ws is None:
        raise ValueError("Allocation worksheet missing")
    values = ws.get_all_values()
    if not values or values[0][:7] != sheets.ALLOC_HEADERS[:7]:
        raise ValueError("Allocation worksheet headers changed")
    records = sheets._rows_to_records(values)
    image = sheets._normalized_allocation_map(records)
    if len(image) != len(records) or any(r.get("Confirm Delete") for r in records):
        raise ValueError("Allocation worksheet contains ambiguous rows or a deletion request")
    return rooms, dr.allocation_image(image)


def _check(cur, generation, kind, observed, desired):
    base = dr.baseline(cur, kind)
    if observed == desired or observed == base:
        return True
    dr.conflict(cur,generation,kind,base,observed,desired)
    return False


def maintain_database_authority(get_conn):
    """B2: re-validate the database inventory and refresh the short TTL.

    Runs in its own short transaction that commits before any Sheets call, so
    the recovery transaction never holds a dr_control row lock over network I/O.
    """
    with dr.transaction(get_conn) as cur:
        cur.execute("SELECT mode, coalesce(extended_until > clock_timestamp(),false), blocked "
                    "FROM public.dr_control WHERE singleton")
        current = cur.fetchone()
        if not current or current[0] != "DATABASE_ONLY" or current[2]:
            return
        ok, errors = dr.verify_database_inventory(cur)
        if ok and current[1]:
            cur.execute("UPDATE public.dr_control SET valid_until=clock_timestamp()+%s * interval '1 second' "
                        "WHERE singleton AND mode='DATABASE_ONLY' AND inventory_source='database' "
                        "AND NOT blocked AND extended_until > clock_timestamp()",
                        (max(1,min(3600,int(os.getenv("DR_INVENTORY_TTL_SECONDS","300")))),))
        elif not ok:
            cur.execute("UPDATE public.dr_control SET blocked=true, reason=%s WHERE singleton",
                        ("Database inventory failed validation: " + "; ".join(errors[:3]),))
            dr.transition(cur,"RECOVERING","Database inventory failed validation","probe")
        else:
            cur.execute("UPDATE public.dr_control SET reason=%s WHERE singleton AND mode='DATABASE_ONLY'",
                        ("Extended database authority expired. An administrator must verify the room inventory.",))


def tick(get_conn):
    maintain_database_authority(get_conn)
    with dr.transaction(get_conn) as election:
        election.execute("SELECT pg_try_advisory_xact_lock(hashtext('hospi_dr_recovery'))")
        if not election.fetchone()[0]:
            return
        election.execute("UPDATE public.dr_monitor SET last_backend=clock_timestamp() WHERE singleton "
                         "AND last_backend < clock_timestamp()-interval '30 seconds'")
        election.execute("SELECT generation FROM public.dr_control WHERE singleton "
                         "AND mode IN ('DATABASE_ONLY','RECOVERING') AND NOT blocked "
                         "AND checkpoint IN ('probe','replay') AND (next_probe IS NULL OR next_probe<=now())")
        row = election.fetchone()
        if not row:
            if dr.state(election)["mode"] == "NORMAL" and sheets._claim_check_pending(get_conn):
                sheets.wake_outbox_worker(get_conn)
            return
        generation = row[0]
        token = dr.replaying.set(generation)
        try:
            ss = sheets._get_spreadsheet()
            rooms, observed = _snapshot(ss)
            desired = dr.allocation_image(sheets._normalized_allocation_map(sheets._read_allocation_state(get_conn)[0]))
            reg_ws = ss.worksheet("Registrations")
            reg_records = sheets._rows_to_records(reg_ws.get_all_values())
            summary_ws = ss.worksheet(sheets.ALLOTTED_TAB)
            summary = sheets.summary_image(summary_ws.get_all_values()[1:])
            with dr.transaction(get_conn) as cur:
                dr.fence_writers(cur)
                s = dr.state(cur,"FOR UPDATE")
                if s["generation"] != generation:
                    return
                if s["checkpoint"] == "probe":
                    cur.execute("UPDATE public.dr_control SET successes=successes+1, next_probe=now()+interval '5 seconds' WHERE singleton")
                    if s["successes"]+1 < max(1,int(os.getenv("DR_RECOVERY_THRESHOLD","2"))):
                        return
                    generation = dr.transition(cur,"RECOVERING","Verifying inventory and queued changes","replay")
                    # Re-read the database after all transactions using the old generation drain.
                    return
                if dr.rooms_digest(rooms) != dr.baseline(cur,"rooms"):
                    dr.conflict(cur,generation,"rooms",dr.baseline(cur,"rooms"),rooms,None)
                    return
                if not _check(cur,generation,"allocations",observed,desired):
                    return
                expected_summary = sheets.summary_image(sheets._build_allotted_rows(cur))
                base_summary = dr.baseline(cur,"summary")
                if summary != expected_summary and summary != (base_summary or []):
                    dr.conflict(cur,generation,"summary",base_summary,summary,expected_summary)
                    return
                if not sheets.registrations_from_csv(cur):
                    input_hash = sheets.registration_input_digest(reg_records)
                    if dr.baseline(cur,"registration_inputs") != input_hash:
                        dr.conflict(cur,generation,"registration inputs",dr.baseline(cur,"registration_inputs"),reg_records,None)
                        return
                    actual = sheets.registration_image(reg_records)
                    cur.execute('SELECT "Payment ID","QR Generated","Merged Into" FROM Registrations')
                    expected = {p:[q or "",m or ""] for p,q,m in cur.fetchall()}
                    base = dr.baseline(cur,"registrations") or {}
                    if len(actual) != len(reg_records) or set(expected) != set(actual):
                        dr.conflict(cur,generation,"registration IDs",base,actual,expected)
                        return
                    changed = [p for p in actual if actual[p] != expected[p]]
                    if any(actual[p] != base.get(p) for p in changed):
                        dr.conflict(cur,generation,"registrations",base,actual,expected)
                        return
                else:
                    changed = []
                cur.execute("SELECT count(*) FROM public.sheet_sync_outbox")
                pending = cur.fetchone()[0]
                if not pending and (observed != desired or summary != expected_summary or changed):
                    jobs = [("allocations",None),("allotted_rooms",None)]
                    if changed:
                        jobs.append(("registrations",changed))
                    sheets.enqueue_outbox_batch(cur,jobs)
                    pending = 1
                if not pending:
                    # Unchanged room config and identical, validated allocation images.
                    validation = sheets.apply_allocation_sheet_snapshot(cur, [
                        dict(zip(sheets.ALLOC_HEADERS, r)) for r in desired])
                    invalid_groups = dr.group_errors(cur)
                    if invalid_groups:
                        validation["invalid_groups"] = invalid_groups
                    if invalid_groups or not validation["ok"] or validation.get("changed"):
                        dr.conflict(cur,generation,"occupancy",desired,validation,desired)
                        return
                    dr.transition(cur,"NORMAL","Outbox drained and occupancy verified","idle")
                    cur.execute("UPDATE public.dr_control SET failures=0, blocked=false, last_sync=now(), "
                                "valid_until=NULL, next_probe=NULL WHERE singleton")
                    return
            for _ in range(8):
                job = sheets._claim_next_outbox_job(get_conn)
                if not job:
                    return
                try:
                    sheets._run_outbox_job(get_conn,job)
                except Exception as exc:
                    sheets._fail_outbox_job(get_conn,job["id"],job["claim_token"],job["attempts"],exc)
                    raise
                sheets._complete_outbox_job(get_conn,job["id"],job["claim_token"])
        except Exception as exc:
            if dr.classification(exc):
                dr.failed(get_conn,exc,generation)
            elif isinstance(exc,(ValueError,sheets.IncomingAllocationEditPending)):
                with dr.transaction(get_conn) as cur:
                    if dr.state(cur,"FOR UPDATE")["generation"] == generation:
                        if dr.state(cur)["mode"] == "DATABASE_ONLY":
                            generation = dr.transition(cur,"RECOVERING","Spreadsheet needs review")
                        dr.conflict(cur,generation,"sheet validation",None,str(exc),None)
            else:
                raise
        finally:
            dr.replaying.reset(token)


def start(get_conn):
    if not dr.enabled():
        return
    def run():
        delay = threading.Event()
        while True:
            try:
                tick(get_conn)
            except Exception:
                log.exception("Recovery check interrupted")
            delay.wait(8)
    threading.Thread(target=run,name="hospi-recovery",daemon=True).start()

