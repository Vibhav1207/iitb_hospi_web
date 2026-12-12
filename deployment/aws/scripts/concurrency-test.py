"""Ubuntu-only synthetic 15-session HTTP test; launches its own isolated Gunicorn.

Requires an EMPTY, initialized loopback database named hospi_aws_test. Inserts
synthetic records only, never deletes/resets data. No Sheets/notification secrets
are forwarded to the server. Leave database for inspection after the run.
"""
import concurrent.futures
import json
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import threading
import time
import uuid

import psycopg
from psycopg.conninfo import conninfo_to_dict
import requests


def main():
    if os.name == "nt":
        raise SystemExit("BLOCKED: run on isolated Ubuntu staging with Gunicorn/PostgreSQL")
    url = os.environ.get("AWS_TEST_DATABASE_URL", "")
    info = conninfo_to_dict(url)
    if info.get("host") != "127.0.0.1" or info.get("dbname") != "hospi_aws_test":
        raise SystemExit("Requires disposable loopback hospi_aws_test database")
    root = Path(__file__).resolve().parents[3]
    prefix = "pay_aws_" + uuid.uuid4().hex[:10]
    with psycopg.connect(url) as conn:
        if conn.execute("SELECT count(*) FROM public.registrations").fetchone()[0]:
            raise SystemExit("Requires empty synthetic database; no reset is performed")
        for gender, hostel in (("Boys", "AWS Boys"), ("Girls", "AWS Girls")):
            for number in range(101, 131):
                conn.execute('INSERT INTO public.rooms ("Hostel Name","Room Number","Hostel Type","Capacity","Bed","Cleaning","Lock Put","Password") VALUES (%s,%s,%s,3,3,true,true,%s)',
                             (hostel, number, gender, "synthetic"))
        for i in range(15):
            conn.execute('INSERT INTO public.registrations ("Payment ID","Name","Total Males","Total Females") VALUES (%s,%s,2,1)',
                         (f"{prefix}_{i}", "Synthetic operator test"))
    # Explicit allowlist; no inherited Google/SMTP/WhatsApp config reaches workers.
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "VIRTUAL_ENV")}
    env.update(DATABASE_URL=url, SECRET_KEY="synthetic-isolated-secret-key-1234567890",
               DESK_PASSWORD="synthetic-login", DISASTER_RECOVERY_ENABLED="0", HOSPITALITY_DEPLOYMENT="test",
               EMAIL_ENABLED="false", WHATSAPP_ENABLED="false", BULK_ALLOT_ENABLED="false",
               LOAD_TEST_MODE="true", DB_POOL_MIN="1", DB_POOL_MAX="12", GUNICORN_WORKERS="1", GUNICORN_THREADS="4")
    port = 18080
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))  # Refuse an existing server/tunnel.
    process = subprocess.Popen([sys.executable, "-m", "gunicorn", "-c", "deployment/aws/gunicorn/gunicorn.conf.py",
                                "--bind", f"127.0.0.1:{port}", "wsgi:application"], cwd=root, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    stop = threading.Event()
    samples = []
    observer = None
    def monitor():
        try:
            with psycopg.connect(url, autocommit=True) as conn:
                while not stop.wait(.1):
                    row = conn.execute("SELECT count(*),count(*) FILTER (WHERE wait_event_type='Lock') FROM pg_stat_activity WHERE datname=current_database()").fetchone()
                    samples.append(row)
        except Exception:
            samples.append((None, None))
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("Isolated Gunicorn exited; inspect configuration on staging")
            try:
                if requests.get(base+"/", timeout=1).status_code == 200:
                    break
            except requests.RequestException:
                pass
            time.sleep(.1)
        else:
            raise RuntimeError("Isolated server readiness timed out")
        tokens = []
        for _ in range(15):
            response = requests.post(base+"/api/app/desk-login", json={"password": "synthetic-login"}, timeout=5)
            response.raise_for_status()
            tokens.append(response.json()["token"])
        barrier = threading.Barrier(15)
        keys = [str(uuid.uuid4()) for _ in range(15)]
        observer = threading.Thread(target=monitor, daemon=True)
        observer.start()
        def allocate(i):
            barrier.wait()
            start = time.perf_counter()
            try:
                response = requests.post(base+"/api/scan", json={"payment_id": f"{prefix}_{i}"},
                                         headers={"Authorization": "Bearer "+tokens[i], "X-Request-ID": keys[i]}, timeout=150)
                ok = response.status_code == 200 and response.json().get("ok") is True
            except (requests.RequestException, ValueError):
                ok = False
            return time.perf_counter()-start, ok
        with concurrent.futures.ThreadPoolExecutor(max_workers=15) as executor:
            results = list(executor.map(allocate, range(15)))
        # Simulate response loss: ignore first results and recover/replay same UUID.
        for i in range(15):
            headers = {"Authorization": "Bearer "+tokens[i], "X-Request-ID": keys[i]}
            status = requests.get(base+"/api/allocation-requests/"+keys[i],
                                  params={"payment_id": f"{prefix}_{i}"}, headers=headers, timeout=15)
            assert status.status_code == 200 and status.json().get("state") == "COMMITTED", "Receipt missing"
            replay = requests.post(base+"/api/scan", json={"payment_id": f"{prefix}_{i}"}, headers=headers, timeout=30)
            assert replay.status_code == 200 and replay.json().get("ok"), "Replay failed"
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM public.allocation_requests WHERE state='COMMITTED'").fetchone()[0] == 15
            rows = conn.execute('SELECT r."Hostel Type",r."Capacity",r."Bed",a."Mem 1",a."Mem 2",a."Mem 3",a."Mem 4",a."Mem 5" FROM public.allocations a JOIN public.rooms r USING ("Hostel Name","Room Number")').fetchall()
            counts = {}
            for gender, capacity, beds, *members in rows:
                members = [m for m in members if m]
                assert len(members) <= min(capacity, beds, 5), "Overbooking"
                for pid in members:
                    counts[pid, gender] = counts.get((pid, gender), 0)+1
            for i in range(15):
                assert counts.get((f"{prefix}_{i}", "Boys")) == 2
                assert counts.get((f"{prefix}_{i}", "Girls")) == 1
            for table in ("allocation_email_outbox", "allocation_whatsapp_outbox"):
                assert conn.execute("SELECT count(*) FROM public."+table).fetchone()[0] == 0
        durations = sorted(r[0]*1000 for r in results)
        valid_samples = [s for s in samples if s[0] is not None]
        print(json.dumps(dict(requests=15, mean_ms=statistics.mean(durations), median_ms=statistics.median(durations),
                              p95_ms=durations[14], max_ms=max(durations), error_rate=sum(not r[1] for r in results)/15,
                              peak_db_connections=max((s[0] for s in valid_samples), default=None),
                              peak_lock_waiters=max((s[1] for s in valid_samples), default=None),
                              monitor_failed=any(s[0] is None for s in samples),
                              scope="Synthetic allocation/replay only; no Sheets, bulk or transport restart acceptance"), indent=2))
        assert all(r[1] for r in results), "Allocation errors"
    finally:
        stop.set()
        if observer:
            observer.join(5)
        process.terminate()
        try:
            process.wait(135)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


if __name__ == "__main__":
    main()
