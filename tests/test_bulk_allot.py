import threading
import time
import unittest
from unittest.mock import patch

import bulk_allot


class BulkWorkerTests(unittest.TestCase):
    def test_start_allows_only_one_worker(self):
        entered = threading.Event()
        release = threading.Event()

        def fake_loop(get_conn, allocate_one):
            entered.set()
            release.wait(1)

        with patch.object(bulk_allot, "_worker_loop", fake_loop):
            self.assertTrue(bulk_allot.start(None, None))
            self.assertTrue(entered.wait(1))
            self.assertFalse(bulk_allot.start(None, None))
            release.set()
            for _ in range(20):
                if not bulk_allot._running:
                    break
                time.sleep(.01)
            self.assertFalse(bulk_allot._running)

    def test_worker_retries_after_transient_failure(self):
        calls = []
        release = threading.Event()

        def fake_loop(get_conn, allocate_one):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("temporary")
            release.set()

        with patch.object(bulk_allot, "_worker_loop", fake_loop), patch.object(bulk_allot.time, "sleep"):
            self.assertTrue(bulk_allot.start(None, None))
            self.assertTrue(release.wait(1))
            self.assertGreaterEqual(len(calls), 2)
            for _ in range(20):
                if not bulk_allot._running:
                    break
                time.sleep(.01)


if __name__ == "__main__":
    unittest.main()
