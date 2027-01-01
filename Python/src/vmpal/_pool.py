"""A bounded supply of fresh, single-use sandboxes."""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from typing import Callable

from ._client import SandboxError
from ._sandbox import Sandbox

_Probe = tuple[Sandbox | None, BaseException | None]


class SandboxPool:
    """Prepare up to size fresh sandboxes from a thread-safe, zero-argument factory.

    Enter a context or call warm() before acquiring. Each acquired sandbox belongs
    to its caller. Close it with its own context manager or delete() after use.
    """

    def __init__(self, factory: Callable[[], Sandbox], size: int = 1):
        if not callable(factory):
            raise TypeError("factory must create a fresh Sandbox.")
        if type(size) is not int or not 1 <= size <= 8:
            raise ValueError("size must be an integer from 1 to 8.")
        self._factory = factory
        self._size = size
        self._workers = ThreadPoolExecutor(max_workers=size, thread_name_prefix="vmpal-pool")
        self._condition = threading.Condition()
        self._started = self._closed = False
        self._finished = threading.Event()
        self._cleanup_error: BaseException | None = None
        self._creating = self._checking = self._callers = 0
        self._ready: deque[Sandbox] = deque()
        self._failures: deque[BaseException] = deque()
        self._queue: deque[object] = deque()
        self._seen: set[str] = set()

    @property
    def stats(self) -> dict[str, int]:
        """Current inventory, creations in flight and callers waiting for a sandbox."""
        with self._condition:
            return {"ready": len(self._ready), "creating": self._creating, "waiting": self._callers}

    def _ensure_open(self) -> None:
        if self._closed:
            raise SandboxError("The sandbox pool is closed.")

    def _fill(self) -> None:
        # Called under the condition. A failed creation occupies its slot until a
        # caller sees the error, so an unavailable host cannot cause a retry loop.
        used = len(self._ready) + self._creating + self._checking + len(self._failures)
        for _ in range(self._size - used):
            self._creating += 1
            self._workers.submit(self._create)

    def _create(self) -> None:
        try:
            box = self._factory()
            identifier = getattr(box, "id", None)
            if (not isinstance(identifier, str) or not identifier or
                    not callable(getattr(box, "info", None)) or not callable(getattr(box, "delete", None))):
                raise SandboxError("The pool factory must return a new Sandbox.")
        except BaseException as error:
            with self._condition:
                self._creating -= 1
                self._failures.append(error)
                self._condition.notify_all()
            return
        with self._condition:
            self._creating -= 1
            if identifier in self._seen:
                self._failures.append(SandboxError("The pool factory returned a sandbox ID it already supplied."))
            else:
                self._seen.add(identifier)
                self._ready.append(box)
            self._condition.notify_all()

    def warm(self) -> SandboxPool:
        """Create the initial inventory and wait for the factory calls to finish."""
        try:
            with self._condition:
                self._ensure_open()
                self._started = True
                self._fill()
                self._condition.wait_for(lambda: self._closed or not self._creating)
                self._ensure_open()
                if self._failures:
                    raise self._failures.popleft()
            return self
        except BaseException:
            self.close()
            raise

    def _probe(self, box: Sandbox) -> _Probe:
        try:
            info = box.info()
            if info.get("id") == box.id and info.get("state") == "ready":
                return box, None
        except BaseException as error:
            if isinstance(error, SandboxError) and error.status in (404, 410):
                return None, None
            # A transport error says nothing about readiness. Keep ownership and
            # require a new check on the next acquisition.
            return box, error
        self._discard(box)
        return None, None

    def _discard(self, box: Sandbox) -> None:
        try:
            box.delete()
        except Exception as error:
            with self._condition:
                if self._cleanup_error is None:
                    self._cleanup_error = error

    def _notify(self, _: Future) -> None:
        with self._condition:
            self._condition.notify_all()

    def _restore(self, probe: Future[_Probe]) -> None:
        # A caller can time out while an HTTP health check is still in flight.
        # This unused sandbox will go through another check on the next claim.
        with self._condition:
            self._checking -= 1
            box, _ = probe.result()
            if box is not None:
                self._ready.append(box)
            self._condition.notify_all()

    def acquire(self, timeout: float | None = None, *, cancel: threading.Event | None = None) -> Sandbox:
        """Claim one fresh sandbox. The timeout in seconds includes its health check.

        A timeout raises TimeoutError. Setting cancel raises concurrent.futures.CancelledError.
        At most 32 callers may wait for this pool, including pending health checks.
        """
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be positive.")
        deadline = time.monotonic() + timeout if timeout is not None else None
        with self._condition:
            self._ensure_open()
            if not self._started:
                raise SandboxError("Enter the sandbox pool or call warm() before acquire().")
            if self._callers >= 32:
                raise SandboxError("The sandbox pool already has 32 waiting callers.", 429)
            ticket = object()
            self._queue.append(ticket)
            self._callers += 1
            probe: Future[_Probe] | None = None
            stale = 0
            try:
                while True:
                    self._ensure_open()
                    if cancel is not None and cancel.is_set():
                        raise CancelledError()
                    left = deadline - time.monotonic() if deadline is not None else None
                    if left is not None and left <= 0:
                        raise TimeoutError("Timed out waiting for a sandbox.")
                    if probe is not None and probe.done():
                        finished, probe = probe, None
                        self._checking -= 1
                        box, error = finished.result()
                        if error is not None:
                            if box is not None:
                                self._ready.append(box)
                            raise error
                        if box is not None:
                            self._fill()
                            return box
                        stale += 1
                        if stale > self._size:
                            raise SandboxError("The pool's replacement sandbox is no longer ready.")
                        self._queue.appendleft(ticket)
                    if probe is None and self._queue[0] is ticket:
                        if self._ready:
                            self._queue.popleft()
                            self._checking += 1
                            probe = self._workers.submit(self._probe, self._ready.popleft())
                            probe.add_done_callback(self._notify)
                            self._condition.notify_all()
                            continue
                        if self._failures:
                            raise self._failures.popleft()
                        self._fill()
                    if cancel is not None:
                        left = min(0.05, left) if left is not None else 0.05
                    self._condition.wait(left)
            finally:
                self._callers -= 1
                if ticket in self._queue:
                    self._queue.remove(ticket)
                if probe is not None:
                    probe.add_done_callback(self._restore)
                self._condition.notify_all()

    def close(self) -> None:
        """Wake all waiters, finish in-flight work, and delete every unclaimed sandbox."""
        with self._condition:
            first = not self._closed
            self._closed = True
            self._condition.notify_all()
        if not first:
            self._finished.wait()
            return
        try:
            with self._condition:
                self._condition.wait_for(lambda: self._callers == 0)
            self._workers.shutdown(wait=True)
            with self._condition:
                boxes = list(self._ready)
                self._ready.clear()
                self._failures.clear()
                self._seen.clear()
            for box in boxes:
                self._discard(box)
            if self._cleanup_error is not None:
                raise self._cleanup_error
        finally:
            self._finished.set()

    def __enter__(self) -> SandboxPool:
        return self.warm()

    def __exit__(self, *_: object) -> None:
        self.close()
