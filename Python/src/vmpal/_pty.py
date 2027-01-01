"""Interactive terminals on VMPal's client-key Linux images."""

from __future__ import annotations

import base64
import binascii
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from . import _fleet
from ._client import Client, SandboxError


@dataclass(frozen=True)
class PTYChunk:
    """Raw terminal bytes. The final chunk can contain data. Truncated indicates a gap before this chunk."""

    data: bytes
    eof: bool
    truncated: bool


@dataclass(frozen=True)
class PTYExit:
    """How a terminal process ended. Output remains available to read()."""

    reason: str
    exit_code: int | None
    signal: str | None


def _dimensions(cols: int, rows: int) -> dict[str, int]:
    if not all(type(n) is int and 1 <= n <= 65535 for n in (cols, rows)):
        raise SandboxError("Terminal columns and rows must be between 1 and 65535.")
    return {"cols": cols, "rows": rows}


def _milliseconds(seconds: float) -> int:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds <= 9_223_372_036:
        raise SandboxError("Use a non-negative process timeout in seconds.")
    return math.ceil(seconds * 1000)


def _deadline(seconds: float | None) -> float | None:
    if seconds is None:
        return None
    _milliseconds(seconds)
    return time.monotonic() + seconds


def _remaining(deadline: float | None) -> float:
    if deadline is None:
        return 60
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Timed out waiting for the terminal.")
    return min(60, left)


def _get(client: Client, path: str, query: dict[str, Any], deadline: float | None) -> dict[str, Any]:
    try:
        return client.call("GET", path, query, timeout=_remaining(deadline), again=deadline is None)
    except SandboxError as error:
        if not error.status and deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for the terminal.") from None
        raise


def _next_logs(client: Client, path: str, cursor: str, encoding: str,
               deadline: float | None = None, *, wait: bool = True, limit: int | None = None) -> dict[str, Any]:
    """Read a toolbox log ring, reporting a gap once if a cursor expires."""
    after = cursor
    while True:
        try:
            query: dict[str, Any] = {"cursor": after, "encoding": encoding}
            if limit is not None:
                query["limit"] = limit
            page = _get(client, path + "/logs", query, deadline)
        except SandboxError as error:
            if error.status != 409 or after == "0":
                raise
            after = "0"
            continue
        frames = page.get("frames")
        if not isinstance(frames, list) or not isinstance(page.get("eof"), bool):
            raise SandboxError("Invalid toolbox log page.")
        if not wait or frames or page["eof"]:
            next_cursor = _cursor(page.get("nextCursor", ""))
            if int(next_cursor) < int(cursor) + bool(frames):
                raise SandboxError("Invalid toolbox log cursor.")
            if after == "0" and cursor != "0":
                page["truncatedHead"] = True
            elif wait:
                page["truncatedHead"] = after == "0" and bool(page.get("truncatedHead"))
            return page
        time.sleep(min(0.1, _remaining(deadline)))


def _write_stdin(client: Client, path: str, data: str | bytes) -> None:
    payload = data.encode() if isinstance(data, str) else data
    body = {"data": base64.b64encode(payload).decode("ascii"), "encoding": "base64"}
    client.call("POST", path + "/stdin", body=body)


def _cursor(value: str) -> str:
    if (not isinstance(value, str) or not value.isascii() or not value.isdecimal()
            or len(value) > 19 or int(value) >= 2**63):
        raise SandboxError("Invalid process log cursor.")
    return value


class PTY:
    """An interactive terminal. Input, resize, wait and cancel can run while a read is pending."""

    def __init__(self, client: Client, path: str, process_id: str, cursor: str = "0"):
        self.id = process_id
        self._client = client
        self._path = path + "/" + _fleet.segment(process_id)
        self._cursor = _cursor(cursor)
        self._eof = False
        self._reading = threading.Lock()

    def read(self, timeout: float | None = None) -> PTYChunk:
        """Wait for data or EOF. A TimeoutError leaves the terminal open and the cursor unchanged."""
        deadline = _deadline(timeout)
        if not self._reading.acquire(blocking=False):
            raise SandboxError("A terminal read is already in progress.")
        try:
            if self._eof:
                return PTYChunk(b"", True, False)
            page = _next_logs(self._client, self._path, self._cursor, "base64", deadline)
            parts = []
            for frame in page["frames"]:
                if not isinstance(frame, dict) or frame.get("channel") != "pty" or not isinstance(frame.get("data"), str):
                    raise SandboxError("Invalid terminal output frame.")
                try:
                    parts.append(base64.b64decode(frame["data"], validate=True))
                except (binascii.Error, ValueError):
                    raise SandboxError("Invalid terminal output encoding.") from None
            self._cursor, self._eof = page["nextCursor"], page["eof"]
            return PTYChunk(b"".join(parts), self._eof, page["truncatedHead"])
        finally:
            self._reading.release()

    def write(self, data: str | bytes) -> None:
        """Send bytes or UTF-8 text. Include a newline to submit a command."""
        _write_stdin(self._client, self._path, data)

    @property
    def cursor(self) -> str:
        """Pass this to box.pty.connect() to resume after the last read."""
        return self._cursor

    def delete(self) -> None:
        """Stop the terminal and discard its logs."""
        self._client.call("DELETE", self._path)

    def resize(self, cols: int, rows: int) -> None:
        """Change the terminal dimensions in characters."""
        self._client.call("POST", self._path + "/resize", body=_dimensions(cols, rows))

    def wait(self, timeout: float | None = None) -> PTYExit:
        """Wait for exit without consuming output. On TimeoutError call wait again or cancel the job."""
        deadline = _deadline(timeout)
        while True:
            # Leave time for the server to return before the client deadline.
            wait_ms = max(1, min(25000, int(_remaining(deadline) * 950)))
            status = _get(self._client, self._path + "/wait", {"timeoutMs": wait_ms}, deadline)
            if status.get("reason") == "timed_out" and status.get("exitCode") is None and not status.get("signal"):
                # A long poll and the process itself can both time out.
                status = _get(self._client, self._path, {}, deadline)
                if status.get("state") != "terminal":
                    continue
            if not status.get("reason"):
                raise SandboxError("Missing terminal exit reason.")
            return PTYExit(status["reason"], status.get("exitCode"), status.get("signal"))

    def cancel(self) -> None:
        """Terminate the process without discarding its remaining output."""
        try:
            self._client.call("POST", self._path + "/signals", body={"signal": "SIGKILL"})
        except SandboxError as error:
            if error.status != 409:  # The terminal already exited.
                raise


class PTYMixin:
    _client: Client
    _toolbox: str | None

    def start(self, argv: Sequence[str] | None = None, *, cols: int = 80, rows: int = 24, cwd: str = "/workspace",
              user: str | None = None, env: Mapping[str, str] | None = None, timeout: float = 0) -> PTY:
        """Open a shell or run argv directly. A nonzero timeout limits process lifetime in seconds."""
        if not self._toolbox:
            raise SandboxError("A PTY requires a Linux image and a VMPal Settings or Fleet client key.")
        body: dict[str, Any] = {"kind": "pty", "stdin": "open", "terminal": _dimensions(cols, rows),
                                "cwd": _fleet.absolute(cwd), "timeoutMs": _milliseconds(timeout)}
        if argv is not None:
            if isinstance(argv, (str, bytes)) or not argv or not all(isinstance(arg, str) for arg in argv) or not argv[0]:
                raise SandboxError("Use a program and arguments as a list of strings.")
            body["argv"] = list(argv)
        if user is not None:
            body["user"] = user
        if env is not None:
            body["env"] = dict(env)
        path = self._toolbox + "/processes"
        # No idempotency key exists for process starts. Never replay this POST.
        result = self._client.call("POST", path, body=body)
        if not isinstance(result.get("id"), str):
            raise SandboxError("Invalid terminal process ID.")
        return PTY(self._client, path, result["id"])
