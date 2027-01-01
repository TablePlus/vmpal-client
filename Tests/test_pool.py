"""SandboxPool ownership, concurrency and failure handling without a live engine."""

import itertools
import threading
import time
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor

from vmpal import SandboxError, SandboxPool


class Box:
    def __init__(self, identifier, probe=None):
        self.id = str(identifier)
        self.probe = probe
        self.deleted = 0
        self.state = "ready"

    def info(self):
        if self.probe:
            self.probe()
        if self.deleted:
            raise SandboxError("gone", 410)
        return {"id": self.id, "state": self.state}

    def delete(self):
        self.deleted += 1


class PoolTests(unittest.TestCase):
    def setUp(self):
        self.boxes = []
        self.counter = itertools.count()

    def create(self):
        box = Box(next(self.counter))
        self.boxes.append(box)
        return box

    def eventually(self, test):
        end = time.monotonic() + 3
        while not test():
            if time.monotonic() > end:
                self.fail("condition did not become true")
            time.sleep(0.005)

    def test_lazy_and_owned(self):
        for invalid in (0, 9, 1.5, True):
            self.assertRaises(ValueError, SandboxPool, self.create, invalid)
        pool = SandboxPool(self.create)
        self.assertRaises(SandboxError, pool.acquire)
        self.assertFalse(self.boxes)
        with pool:
            self.assertEqual(pool.stats, {"ready": 1, "waiting": 0, "creating": 0})
            first = pool.acquire(timeout=2)
            self.eventually(lambda: pool.stats["ready"] == 1)
            self.assertEqual(len(self.boxes), 2)
        self.assertEqual(first.deleted, 0)
        self.assertEqual(self.boxes[1].deleted, 1)
        pool.close()
        self.assertEqual(self.boxes[1].deleted, 1)
        self.assertRaises(SandboxError, pool.warm)
        self.assertRaises(SandboxError, pool.acquire)

    def test_parallel_unique(self):
        with SandboxPool(self.create, 4) as pool, ThreadPoolExecutor(16) as workers:
            owned = list(workers.map(lambda _: pool.acquire(timeout=5), range(64)))
            self.assertEqual(len(set(b.id for b in owned)), 64)
        self.assertEqual(len(self.boxes), 68)
        self.assertTrue(all(b.deleted == int(b not in owned) for b in self.boxes))

    def test_reject_duplicate_ids(self):
        box = Box(1)
        with SandboxPool(lambda: box) as pool:
            self.assertIs(pool.acquire(timeout=2), box)
            self.assertRaisesRegex(SandboxError, "already supplied", pool.acquire, timeout=2)
        self.assertEqual(box.deleted, 0)

    def test_stale_and_deleted(self):
        with SandboxPool(self.create, 2) as pool:
            self.boxes[0].state = "failed"
            self.boxes[1].delete()
            fresh = pool.acquire(timeout=2)
            self.assertNotIn(fresh, self.boxes[:2])
            self.assertEqual(self.boxes[0].deleted, 1)
            self.assertEqual(self.boxes[1].deleted, 1)

    def test_mismatched_or_missing_id(self):
        with self.assertRaises(SandboxError):
            with SandboxPool(lambda: None):
                self.fail("invalid factory")
        with SandboxPool(self.create) as pool:
            self.boxes[0].info = lambda: {"id": "another", "state": "ready"}
            self.assertIsNot(pool.acquire(timeout=2), self.boxes[0])
            self.assertEqual(self.boxes[0].deleted, 1)

    def test_cleanup_attempts_every_unclaimed_sandbox(self):
        pool = SandboxPool(self.create, 3).warm()

        def fail():
            raise RuntimeError("delete failed")

        self.boxes[0].delete = fail
        self.assertRaisesRegex(RuntimeError, "delete failed", pool.close)
        self.assertTrue(all(b.deleted == 1 for b in self.boxes[1:]))

    def test_no_unbounded_retry(self):
        def failed():
            if not self.boxes:
                return self.create()
            self.boxes.append(None)
            raise SandboxError("Host full", 429)

        with SandboxPool(failed) as pool:
            pool.acquire(timeout=2)
            self.assertRaisesRegex(SandboxError, "Host full", pool.acquire, timeout=2)
            self.assertEqual(len(self.boxes), 2)
        self.boxes.clear()

        def stale():
            box = self.create()
            box.state = "deleted"
            return box

        with SandboxPool(stale) as pool:
            self.assertRaisesRegex(SandboxError, "no longer ready", pool.acquire, timeout=2)
            self.assertEqual(len(self.boxes), 2)

    def test_retry_info_after_unavailable(self):
        def unavailable():
            raise SandboxError("unavailable", 503)

        with SandboxPool(self.create) as pool:
            box = self.boxes[0]
            box.probe = unavailable
            self.assertRaisesRegex(SandboxError, "unavailable", pool.acquire, timeout=2)
            self.assertEqual(box.deleted, 0)
            box.probe = None
            self.assertIs(pool.acquire(timeout=2), box)

    def test_partial_startup_cleanup(self):
        lock = threading.Lock()

        def partial():
            with lock:
                if not self.boxes:
                    return self.create()
                raise RuntimeError("creation failed")

        with self.assertRaisesRegex(RuntimeError, "creation failed"):
            SandboxPool(partial, 2).warm()
        self.assertEqual(self.boxes[0].deleted, 1)

    def test_timeout_during_probe(self):
        started = threading.Event()
        release = threading.Event()

        def probe():
            started.set()
            release.wait(3)

        box = Box(1, probe)
        with SandboxPool(lambda: box) as pool:
            try:
                self.assertRaises(TimeoutError, pool.acquire, timeout=0.1)
                self.assertTrue(started.is_set())
            finally:
                release.set()
            self.eventually(lambda: pool.stats["ready"] == 1)
            self.assertIs(pool.acquire(timeout=2), box)

    def test_waiter_limit_cancel_and_close(self):
        release = threading.Event()
        cancel = threading.Event()

        def slow():
            if self.boxes:
                release.wait(5)
            return self.create()

        pool = SandboxPool(slow).warm()
        with ThreadPoolExecutor(34) as workers:
            try:
                first = pool.acquire(timeout=2)
                self.assertEqual(pool.stats["creating"], 1)
                cancelled = workers.submit(pool.acquire, cancel=cancel)
                pending = [workers.submit(pool.acquire) for _ in range(31)]
                self.eventually(lambda: pool.stats["waiting"] == 32)
                with self.assertRaises(SandboxError) as caught:
                    pool.acquire(timeout=1)
                self.assertEqual(caught.exception.status, 429)
                cancel.set()
                self.assertRaises(CancelledError, cancelled.result, timeout=2)
                closing = workers.submit(pool.close)
                for future in pending:
                    self.assertRaisesRegex(SandboxError, "closed", future.result, timeout=2)
                self.assertFalse(closing.done())
            finally:
                release.set()
                pool.close()
            closing.result(timeout=2)
            self.assertEqual(first.deleted, 0)
            self.assertEqual(self.boxes[1].deleted, 1)
            self.assertEqual(pool.stats, {"ready": 0, "waiting": 0, "creating": 0})


if __name__ == "__main__":
    unittest.main()
