"""What api.py and libraries.py share: groups of checks that run at the same time, and an answer from each."""
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

IMAGE = "alpine:3.24"
# The least a sandbox takes: a dozen at once then fit on a computer with 12 GB.
MEMORY_MB = 512
# VMPal's promise for a program that was killed: 5 s of grace, and a margin for a busy computer.
GONE_SECONDS = 10

_lock = threading.Lock()
_group = threading.local()
_failures: list = []
_count = 0


def check(condition: object, what: str, detail: object = "") -> bool:
    global _count
    with _lock:
        _count += 1
        if not condition:
            _failures.append(what)
            _group.failed = True
            print(f"FAIL  {what}  {detail!r:.600}", flush=True)
    return bool(condition)


def until(seconds: float, condition: Callable[[], object]) -> Optional[float]:
    """Seconds until condition was true, None if it never was."""
    start = time.monotonic()
    while True:
        if condition():
            return time.monotonic() - start
        if time.monotonic() - start > seconds:
            return None
        time.sleep(0.1)


def run(groups: "dict[str, Callable[[], None]]", at_once: int = 6) -> None:
    def one(name: str, group: Callable[[], None]) -> None:
        start = time.monotonic()
        _group.failed = False
        try:
            group()
        except Exception:
            check(False, f"{name}: stopped", traceback.format_exc(limit=-4))
        with _lock:
            print(f"{'    ' if _group.failed else 'ok  '}  {name}  {time.monotonic() - start:.1f} s", flush=True)

    with ThreadPoolExecutor(at_once) as pool:
        list(pool.map(lambda item: one(*item), groups.items()))
    print(f"{_count - len(_failures)} of {_count} checks passed")
    sys.exit(1 if _failures else 0)
