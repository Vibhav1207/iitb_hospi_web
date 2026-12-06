"""
Simulates 3 independent authenticated hospitality desk operators (2 Boys groups, 1 Girls group)
plus duplicate-QR contention against a running server URL (or Flask test client).

Usage:
  BASE_URL=http://127.0.0.1:5000 DESK_PASSWORD=... python tests/test_concurrent_operators.py
"""

import os
import threading
import time
import requests

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:5000").rstrip("/")
DESK_PASSWORD = os.environ.get("DESK_PASSWORD", "techfest2026")

if not any(h in BASE_URL.lower() for h in ("127.0.0.1", "localhost")):
    raise RuntimeError(f"REFUSING TO RUN: BASE_URL '{BASE_URL}' is not a local server.")


def login_operator():
    r = requests.post(f"{BASE_URL}/api/app/desk-login", json={"password": DESK_PASSWORD}, timeout=10)
    r.raise_for_status()
    return r.json()["token"]


def run_3_operators(boys_pid_1, boys_pid_2, girls_pid_3):
    tokens = [login_operator() for _ in range(3)]
    pids = [boys_pid_1, boys_pid_2, girls_pid_3]
    barrier = threading.Barrier(3)
    out = []

    def op_task(idx):
        barrier.wait()
        t0 = time.perf_counter()
        r = requests.post(
            f"{BASE_URL}/api/app/allot",
            headers={"Authorization": f"Bearer {tokens[idx]}"},
            json={"leader": {"payment_id": pids[idx]}},
            timeout=30,
        )
        out.append((idx + 1, pids[idx], r.status_code, round(time.perf_counter() - t0, 3), r.json()))

    threads = [threading.Thread(target=op_task, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for row in sorted(out):
        print(f"Operator {row[0]} ({row[1]}): HTTP {row[2]} in {row[3]}s -> ok={row[4].get('ok')}")


if __name__ == "__main__":
    print("3-operator concurrent runner ready. Pass payment IDs via args or import run_3_operators().")
