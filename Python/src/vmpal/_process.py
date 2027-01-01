"""Manage processes and reconnect to shells on client-key Linux sandboxes."""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generator, Literal, Mapping, Sequence

from . import _fleet
from ._client import Client, SandboxError, VMPalNotRunning
from ._errors import refusal
from ._pty import PTY, PTYMixin, _cursor, _milliseconds, _next_logs, _write_stdin

if TYPE_CHECKING:
    from ._sandbox import Result

_Stdin = Literal["open", "closed"]
_KeepLogs = Literal["on_exit_ttl", "until_cleanup", "none"]


@dataclass(frozen=True)
class ProcessInfo:
    id: str
    kind: str
    state: str
    name: str | None
    tag: str | None
    session_id: str | None
    pid: int | None
    user: str | None
    cwd: str
    stdin: str
    keep_logs: str
    argv: list[str] | None
    shell_command: str | None
    shell: str | None
    resolved_shell: str | None
    code: str | None
    language: str | None
    login: bool | None
    terminal: dict[str, int] | None
    timeout_ms: int | None
    created_at: str | None
    started_at: str | None
    exited_at: str | None
    reason: str | None
    signal: str | None
    exit_code: int | None
    truncated_head: bool
    first_available_cursor: str
    last_cursor: str


@dataclass(frozen=True)
class ProcessFrame:
    """A log frame. Timestamp is in Unix milliseconds."""

    channel: str
    data: str
    cursor: str
    timestamp: int


@dataclass(frozen=True)
class ProcessLogs:
    """A page of retained output. Pass next_cursor to logs() for the next page."""

    frames: list[ProcessFrame]
    next_cursor: str
    first_available_cursor: str
    truncated_head: bool
    eof: bool


def _id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise SandboxError("Invalid process ID.")
    return value


def _info(raw: dict[str, Any]) -> ProcessInfo:
    return ProcessInfo(
        id=_id(raw.get("id")), kind=raw["kind"], state=raw["state"], name=raw.get("name"), tag=raw.get("tag"),
        session_id=raw.get("sessionId"), pid=raw.get("pid"), user=raw.get("user"), cwd=raw.get("cwd", ""),
        stdin=raw.get("stdin", "closed"), keep_logs=raw.get("keepLogs", ""), argv=raw.get("argv"),
        shell_command=raw.get("shellCommand"), shell=raw.get("shell"), resolved_shell=raw.get("resolvedShell"),
        code=raw.get("code"), language=raw.get("language"), login=raw.get("login"), terminal=raw.get("terminal"),
        timeout_ms=raw.get("timeoutMs"), created_at=raw.get("createdAt"), started_at=raw.get("startedAt"),
        exited_at=raw.get("exitedAt"), reason=raw.get("reason"), signal=raw.get("signal"), exit_code=raw.get("exitCode"),
        truncated_head=raw.get("truncatedHead", False), first_available_cursor=raw.get("firstAvailableCursor", "0"),
        last_cursor=raw.get("lastCursor", "0"))


@dataclass(frozen=True)
class ProcessLogEvent:
    """One output frame, a warning about missing data, the final state, or EOF."""

    type: Literal["log", "warning", "state", "eof"]
    cursor: str
    frame: ProcessFrame | None = None
    state: ProcessInfo | None = None
    message: str = ""


def _stream_event(name: bytes, event_id: bytes, data: bytearray, process_id: str) -> ProcessLogEvent:
    try:
        raw = json.loads(data)
        if not isinstance(raw, dict):
            raise ValueError
        if name == b"error":
            raise SandboxError(str(raw.get("message") or "Process log stream failed."))
        cursor = _cursor(raw["cursor"])
        if event_id != cursor.encode():
            raise ValueError
        if name == b"log":
            if not (int(cursor) and isinstance(raw["channel"], str) and raw["channel"]
                    and isinstance(raw["data"], str) and type(raw["timestamp"]) is int):
                raise ValueError
            frame = ProcessFrame(raw["channel"], raw["data"], cursor, raw["timestamp"])
            return ProcessLogEvent("log", cursor, frame=frame)
        if name == b"warning" and isinstance(raw["message"], str):
            return ProcessLogEvent("warning", cursor, message=raw["message"])
        if name == b"state" and raw["id"] == process_id and raw["state"] == "terminal":
            return ProcessLogEvent("state", cursor, state=_info(raw))
        if name == b"eof":
            return ProcessLogEvent("eof", cursor)
    except (KeyError, ValueError, RecursionError):
        pass
    raise SandboxError("Invalid process log event.")


def _read_events(response: http.client.HTTPResponse, process_id: str) -> Generator[ProcessLogEvent, None, None]:
    limit = 1 << 20  # Allow for JSON escaping of a 64 KiB output frame.
    name = event_id = b""
    data = bytearray()
    while True:
        line = response.readline(limit + 1)
        if not line:
            raise ConnectionError("Process log stream ended before EOF.")
        if len(line) > limit:
            raise SandboxError("Process log event exceeds 1 MiB.")
        line = line.rstrip(b"\r\n")
        if not line:
            if name or data:
                yield _stream_event(name, event_id, data, process_id)
            name = event_id = b""
            data.clear()
            continue
        key, _, value = line.partition(b":")
        if key == b"event":
            name = value.strip()
        elif key == b"id":
            event_id = value.strip()
        elif key == b"data":
            if len(data) + len(value) >= limit:
                raise SandboxError("Process log event exceeds 1 MiB.")
            data.extend(value + b"\n")


class ProcessLogStream:
    """A closeable iterator. Use a context manager to disconnect on early exit."""

    def __init__(self, process: ProcessHandle, cursor: str, encoding: str):
        self._stopped = threading.Event()
        self._socket: socket.socket | None = None
        self._reading = threading.Lock()
        self._iterator = self._events(process, cursor, encoding)

    def __iter__(self) -> ProcessLogStream:
        return self

    def __next__(self) -> ProcessLogEvent:
        with self._reading:
            if not self._stopped.is_set():
                event = next(self._iterator)
                if not self._stopped.is_set():
                    return event
            self._iterator.close()
            raise StopIteration

    def __enter__(self) -> ProcessLogStream:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        """Disconnect without killing the process. Safe to call from another thread."""
        self._stopped.set()
        sock = self._socket
        if sock is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass
        with self._reading:
            self._iterator.close()

    def _opened(self, connection: http.client.HTTPConnection) -> None:
        self._socket = connection.sock  # getresponse detaches the socket for Connection: close.
        if self._stopped.is_set():
            connection.close()
            raise ConnectionError

    def _events(self, process: ProcessHandle, cursor: str, encoding: str) -> Generator[ProcessLogEvent, None, None]:
        last = int(cursor)
        state_sent = False
        for attempt in range(3):
            if self._stopped.wait(0.1 * attempt):
                return
            query = {"cursor": str(last), "follow": "true", "encoding": encoding}
            try:
                connection, response = process._client.open("GET", process._path + "/logs", query,
                                                            {"Accept": "text/event-stream"}, 60, opened=self._opened)
                with closing(connection), closing(response):
                    if response.status != 200:
                        raise refusal(response.status, response.read(1 << 20), response.getheader("Retry-After"),
                                      process._client.redacted)
                    if response.headers.get_content_type() != "text/event-stream":
                        raise SandboxError("Expected a process log stream.")
                    for event in _read_events(response, process.id):
                        if self._stopped.is_set():
                            return
                        n = int(event.cursor)
                        if event.type in ("log", "warning") and n <= last:
                            continue
                        if n < last:
                            raise SandboxError("Process log cursor moved backwards.")
                        if event.type == "state":
                            if state_sent:
                                continue
                            state_sent = True
                        if event.type == "eof" and (not state_sent or n != last):
                            raise SandboxError("Unexpected process stream end.")
                        # Starting at zero can silently skip expired frames.
                        before = n - 1 if event.type == "log" else n
                        if event.type != "warning" and before > last:
                            yield ProcessLogEvent("warning", str(before), message="Earlier output is no longer available.")
                        last = n
                        if event.type == "eof":
                            break
                        yield event
                yield event
                return
            except (OSError, http.client.HTTPException, SandboxError) as error:
                if self._stopped.is_set():
                    return
                if isinstance(error, SandboxError) and not isinstance(error, VMPalNotRunning):
                    if error.status not in (502, 503, 504) or attempt == 2:
                        raise
                if attempt == 2:
                    raise SandboxError("The process log stream disconnected before EOF.") from None
            finally:
                self._socket = None


def _launch(client: Client, base: str, timeout: float, **fields: Any) -> str:
    if fields.get("stdin", "closed") not in ("closed", "open"):
        raise SandboxError("stdin must be 'open' or 'closed'.")
    body = {k: v for k, v in fields.items() if v is not None}
    body["timeoutMs"] = _milliseconds(timeout)
    if "env" in body:
        body["env"] = dict(body["env"])
    # A dropped response must never cause a second launch.
    return _id(client.call("POST", base, body=body).get("id"))


class ProcessHandle:
    """A process on the original sandbox connection."""

    def __init__(self, client: Client, base: str, process_id: str):
        self.id = _id(process_id)
        self._client = client
        self._base = base
        self._path = base + "/" + self.id

    def info(self) -> ProcessInfo:
        info = _info(self._client.call("GET", self._path, again=True))
        if info.id != self.id:
            raise SandboxError("Unexpected process ID.")
        return info

    def logs(self, cursor: str = "0", *, limit: int | None = None,
             encoding: Literal["text", "base64"] = "text") -> ProcessLogs:
        """Read one page immediately. An expired cursor resumes at the oldest retained frame."""
        if encoding not in ("text", "base64") or (limit is not None and (type(limit) is not int or limit < 1)):
            raise SandboxError("Invalid log options.")
        page = _next_logs(self._client, self._path, _cursor(cursor), encoding, wait=False, limit=limit)
        frames = [ProcessFrame(f["channel"], f["data"], f.get("cursor", ""), f.get("timestamp", 0))
                  for f in page["frames"]]
        return ProcessLogs(frames, page["nextCursor"], page.get("firstAvailableCursor", "0"),
                           bool(page.get("truncatedHead")), page["eof"])

    def stream_logs(self, cursor: str = "0", *, encoding: Literal["text", "base64"] = "text") -> ProcessLogStream:
        """Follow output from this cursor, reconnecting up to twice if disconnected."""
        if encoding not in ("text", "base64"):
            raise SandboxError("Invalid log encoding.")
        return ProcessLogStream(self, _cursor(cursor), encoding)

    def wait(self) -> Result:
        """Collect retained stdout and stderr independently of calls to logs()."""
        from ._sandbox import Command
        reader = _fleet.Process.connect(self._client, self._base, self.id)
        return Command(self._base, [], reader.first, reader, _client=self._client).wait()

    def write_stdin(self, data: str | bytes) -> None:
        """Send bytes or UTF-8 text to a command started with stdin='open'."""
        _write_stdin(self._client, self._path, data)

    def close_stdin(self) -> None:
        self._client.call("POST", self._path + "/stdin", body={"eof": True})

    def kill(self, signal: str = "SIGKILL", *, escalate_after: float = 0, escalate_to: str | None = None) -> None:
        """Send a signal and optionally escalate after a delay in seconds."""
        body: dict[str, Any] = {"signal": signal}
        delay = _milliseconds(escalate_after)
        if delay:
            body["escalateAfterMs"] = delay
            if escalate_to:
                body["escalateTo"] = escalate_to
        elif escalate_to:
            raise SandboxError("Escalation needs a positive delay.")
        self._client.call("POST", self._path + "/signals", body=body)

    def delete(self) -> None:
        """Stop the process and remove its record and logs."""
        self._client.call("DELETE", self._path)


class ShellSession(ProcessHandle):
    """A shell that retains its variables and working directory between commands."""

    def get(self) -> ProcessInfo:
        """Verify this process is a shell session and return its current status."""
        info = self.info()
        if info.kind != "session":
            raise SandboxError("This process is not a shell session.")
        return info

    def delete(self) -> None:
        """Stop the shell after verifying the session ID."""
        self.get()
        super().delete()

    def start(self, script: str, *, name: str | None = None, tag: str | None = None, timeout: float = 0,
              stdin: _Stdin = "closed", keep_logs: _KeepLogs = "on_exit_ttl") -> ProcessHandle:
        process_id = _launch(self._client, self._base, timeout, kind="exec", sessionId=self.id,
                             shellCommand=script, name=name, tag=tag, stdin=stdin, keepLogs=keep_logs)
        return ProcessHandle(self._client, self._base, process_id)

    def run(self, script: str, *, name: str | None = None, tag: str | None = None, timeout: float = 0,
            keep_logs: _KeepLogs = "on_exit_ttl") -> Result:
        return self.start(script, name=name, tag=tag, timeout=timeout, keep_logs=keep_logs).wait()


class Processes:
    def __init__(self, client: Client, toolbox: str | None):
        self._client = client
        self._toolbox = toolbox

    @property
    def _base(self) -> str:
        if not self._toolbox:
            raise SandboxError("Process management requires a Linux image with a Settings or Fleet key.")
        return self._toolbox + "/processes"

    def list(self, *, tag: str | None = None, name: str | None = None, kind: str | None = None,
             state: str | None = None, session_id: str | None = None, pid: int | None = None) -> list[ProcessInfo]:
        fields = {"tag": tag, "name": name, "kind": kind, "state": state, "sessionId": session_id, "pid": pid}
        query = {k: v for k, v in fields.items() if v is not None}
        return [_info(item) for item in self._client.call("GET", self._base, query, again=True)["items"]]

    def get(self, process_id: str) -> ProcessInfo:
        return self.connect(process_id).info()

    def connect(self, process_id: str) -> ProcessHandle:
        """Restore a handle by ID without launching a command."""
        return ProcessHandle(self._client, self._base, process_id)

    def start(self, argv: Sequence[str], *, name: str | None = None, tag: str | None = None,
              cwd: str = "/workspace", env: Mapping[str, str] | None = None, user: str | None = None,
              stdin: _Stdin = "closed", timeout: float = 0, keep_logs: _KeepLogs = "on_exit_ttl") -> ProcessHandle:
        """Start a program. Timeouts are in seconds and zero means no limit."""
        if isinstance(argv, (str, bytes)) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0]:
            raise SandboxError("Use a program and arguments as a list of strings.")
        return self.connect(_launch(self._client, self._base, timeout, kind="exec", argv=list(argv), name=name,
                                    tag=tag, cwd=_fleet.absolute(cwd), env=env, user=user, stdin=stdin, keepLogs=keep_logs))

    def kill_all(self, tag: str, *, timeout: float = 0) -> list[str]:
        """Kill matching process groups and return their IDs."""
        if not isinstance(tag, str) or not tag.strip():
            raise SandboxError("A process tag is required.")
        body = {"tag": tag, "timeoutMs": _milliseconds(timeout)}
        return self._client.call("POST", self._base + ":kill", body=body)["processIds"]

    def create_session(self, *, cwd: str = "/workspace", env: Mapping[str, str] | None = None, user: str | None = None,
                       shell: str | None = None, login: bool = False, name: str | None = None, tag: str | None = None,
                       timeout: float = 0) -> ShellSession:
        return self.connect_session(_launch(self._client, self._base, timeout, kind="session", cwd=_fleet.absolute(cwd),
                                            user=user, env=env, shell=shell, login=login, name=name, tag=tag))

    def connect_session(self, session_id: str) -> ShellSession:
        return ShellSession(self._client, self._base, session_id)


class Terminals(PTYMixin):
    """Manage terminals without creating a new process on reconnect."""

    def __init__(self, client: Client, toolbox: str | None):
        self._client = client
        self._toolbox = toolbox
        self._processes = Processes(client, toolbox)

    def list(self) -> list[ProcessInfo]:
        return self._processes.list(kind="pty")

    def get(self, process_id: str) -> ProcessInfo:
        info = self._processes.get(process_id)
        if info.kind != "pty":
            raise SandboxError("This process is not a terminal.")
        return info

    def connect(self, process_id: str, *, cursor: str = "0") -> PTY:
        """Read from the oldest retained frame or resume from a previous terminal's cursor."""
        _cursor(cursor)
        info = self.get(process_id)
        return PTY(self._client, self._processes._base, info.id, cursor)

    def delete(self, process_id: str) -> None:
        self.connect(process_id).delete()
