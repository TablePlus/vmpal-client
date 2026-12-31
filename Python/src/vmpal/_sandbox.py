from __future__ import annotations

import http.client
import os
import posixpath
import socket
import tempfile
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union
from urllib.parse import quote

from . import _archive, _fleet
from ._client import CHUNK, Client, SandboxError, fleet_mode

# Under the 30 to 100 s that proxies and MCP clients give an answer.
WAIT = 25

_client = Client()
_holds: "weakref.WeakSet[_Hold]" = weakref.WeakSet()
Output = Callable[[str], None]
PathLike = Union[str, "os.PathLike[str]"]


@dataclass(frozen=True)
class Result:
    """How a command ended."""

    #: None when it never ran to its end (the sandbox went, or the command couldn't start).
    exit_code: Optional[int]
    stdout: str
    stderr: str
    #: succeeded, failed, timedOut, cancelled, outOfMemory, denied or lost.
    state: str
    reason: str = ""
    seconds: float = 0
    #: Output came faster than it was read, past output_limit: its oldest part is missing.
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.state == "succeeded"


class CommandFailed(SandboxError):
    """A command run with check=True didn't end with exit status 0."""

    def __init__(self, command: Sequence[str], result: Result):
        ending = result.reason or f"exit status {result.exit_code}"
        tail = result.stderr.strip()[-2000:]
        super().__init__(f"{' '.join(command)[:200]}: {ending}" + (f"\n{tail}" if tail else ""))
        self.command = list(command)
        self.result = result


class _Hold(threading.Thread):
    """An open connection for the sandbox's life: VMPal deletes the sandbox a few seconds after it goes, so with this program,
    even one that crashed or was killed."""

    def __init__(self, path: str):
        super().__init__(name="vmpal-sandbox", daemon=True)
        self._path = path
        self._closed = False
        self._connection: Optional[http.client.HTTPConnection] = None
        self._guard = threading.Lock()
        _holds.add(self)

    def _keep(self, connection: http.client.HTTPConnection) -> None:
        with self._guard:
            self._connection = connection

    def run(self) -> None:
        while not self._closed:
            try:
                connection, response = _client.open("GET", self._path, {}, {}, 60, opened=self._keep)
                try:
                    if 400 <= response.status < 500:
                        return
                    while line := response.readline():
                        if b"ended" in line:
                            return
                finally:
                    with self._guard:
                        self._connection = None
                        connection.close()
            except (OSError, http.client.HTTPException, SandboxError, ValueError, AttributeError):
                pass
            if not self._closed:
                time.sleep(0.5)

    def close(self) -> None:
        self._closed = True
        with self._guard:
            sock = self._connection.sock if self._connection else None
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def forget(self) -> None:
        """In a forked child, whose copy of the connection would keep the sandbox after the parent went."""
        self._closed = True
        sock = self._connection.sock if self._connection else None
        if sock:
            os.close(sock.detach())


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=lambda: [hold.forget() for hold in list(_holds)])


class Command:
    """A command that Sandbox.start started."""

    def __init__(self, path: str, command: list[str], answer: dict[str, Any], process: Optional[_fleet.Process] = None):
        self.id: str = answer["jobId"]
        self.command = command
        self._process = process
        self._path = f"{path}/exec/{quote(self.id, safe='')}"
        self._stdout: list[str] = []
        self._stderr: list[str] = []
        self._offsets = {"stdout": 0, "stderr": 0}
        self._truncated = False
        self._result: Optional[Result] = None
        self._new: list[tuple[str, str]] = []
        self._take(answer)

    def _take(self, answer: dict[str, Any]) -> None:
        if self._process:
            chunks = answer["chunks"]
            self._truncated = self._truncated or answer["truncated"]
        else:
            chunks = [(name, answer[name]) for name in self._offsets if answer.get(name)]
            for name in self._offsets:
                self._offsets[name] = answer.get(name + "Offset", self._offsets[name])
                self._truncated = self._truncated or bool(answer.get(name + "Skipped"))
        for name, text in chunks:
            (self._stdout if name == "stdout" else self._stderr).append(text)
            self._new.append((name, text))
        if answer["state"] not in ("starting", "running"):
            self._result = Result(exit_code=answer.get("exitCode"), stdout="".join(self._stdout), stderr="".join(self._stderr),
                                  state=answer["state"], reason=answer.get("reason", ""), seconds=answer.get("durationSeconds", 0),
                                  truncated=self._truncated)

    def _read(self, wait: int) -> None:
        if self._process:
            self._take(self._process.poll(bool(wait)))
        else:
            self._take(_client.call("GET", self._path, self._offsets, wait=wait, again=True))

    @property
    def running(self) -> bool:
        if self._result is None:
            if self._process:
                return self._process.running()
            self._read(0)
        return self._result is None

    def output(self) -> Iterable[tuple[str, str]]:
        """Its output as it comes: ("stdout", text) or ("stderr", text), until it ends."""
        while True:
            while self._new:
                yield self._new.pop(0)
            if self._result is not None:
                return
            self._read(WAIT)

    def wait(self, on_stdout: Optional[Output] = None, on_stderr: Optional[Output] = None) -> Result:
        """Waits for its end, giving output to on_stdout and on_stderr as it comes."""
        for name, text in self.output():
            listener = on_stdout if name == "stdout" else on_stderr
            if listener:
                listener(text)
        assert self._result is not None
        return self._result

    def _cancel(self) -> None:
        if self._result is None:
            if self._process:
                self._process.cancel()
            else:
                _client.call("POST", self._path + "/cancel", again=True)

    def cancel(self) -> Result:
        """Ends it: SIGTERM, then SIGKILL 5 seconds later."""
        self._cancel()
        return self.wait()


class Files:
    """A sandbox's files. Its paths are absolute, or relative to /workspace."""

    def __init__(self, path: str, toolbox: Optional[str] = None):
        self._path = path
        self._toolbox = toolbox

    def read(self, path: str) -> bytes:
        if self._toolbox:
            return b"".join(_client.download(self._toolbox + "/files/download", {"path": _fleet.absolute(path)}))
        return b"".join(_client.download(self._path + "/file", {"path": path}))

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        return self.read(path).decode(encoding)

    def write(self, path: str, content: Union[str, bytes]) -> None:
        """Writes a file, making its folders."""
        data = content.encode() if isinstance(content, str) else bytes(content)

        def write(send: Callable[[bytes], None]) -> None:
            for start in range(0, len(data), CHUNK):
                send(data[start:start + CHUNK])

        if self._toolbox:
            _client.upload(self._toolbox + "/files/upload", {"path": _fleet.absolute(path), "atomic": "true"}, write, multipart=True)
        else:
            _client.upload(self._path + "/file", {"path": path}, write)

    def upload(self, source: PathLike, destination: str = "/workspace") -> None:
        """Copies in from this computer: a folder's contents into a folder, or a file as destination (or into it, when it
        ends with /). Links stay links."""
        item = Path(source)
        if not item.exists():
            raise FileNotFoundError(f"There's nothing at {item} on this computer.")
        if item.is_dir():
            folder, name, item = destination, "", item.resolve()
        else:
            target = _fleet.absolute(destination) if self._toolbox else posixpath.normpath(posixpath.join("/workspace", destination))
            folder, name = (target, item.absolute().name) if destination.endswith("/") else posixpath.split(target)
            if not name:
                raise ValueError("destination names a file, or a folder with / at its end.")
            item = item.resolve()
        if self._toolbox:
            _fleet.upload(_client, self._toolbox, item, folder, name)
        else:
            _client.upload(self._path + "/archive", {"path": folder}, lambda send: _archive.pack(item, name, send))

    def download(self, source: str, destination: PathLike) -> None:
        """Copies out to this computer: a folder's contents into a folder, a file as a file. Files of the same names are
        replaced, and nothing else is removed. Links stay links."""
        target = Path(destination)
        parent = target.absolute().parent
        parent.mkdir(parents=True, exist_ok=True)
        # Beside the destination, so the last step is a move on the same drive.
        with tempfile.TemporaryDirectory(prefix=".vmpal-copy-", dir=parent, ignore_cleanup_errors=True) as staging:
            folder = Path(staging)
            if self._toolbox:
                _fleet.download(_client, self._toolbox, source, folder)
            else:
                _archive.unpack(_client.download(self._path + "/archive", {"path": source}), folder)
            items = list(folder.iterdir())
            if len(items) != 1:
                raise SandboxError(f"The sandbox's archive of {source} wasn't one item. Nothing was copied.")
            _archive.merge(items[0], parent / target.name if target.name else target.absolute())


@dataclass
class Sandbox:
    """A throwaway Linux VM. A with statement deletes it at the block's end.
    The native engine can also delete it on program exit. Fleet uses idle and lifetime limits."""

    id: str
    _hold: Optional[_Hold] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._toolbox = "/toolbox/" + _fleet.segment(self.id) if fleet_mode() else None
        self._path = "/sandboxes/" + quote(self.id, safe="")
        self.files = Files(self._path, self._toolbox)

    @classmethod
    def create(cls, image: str, *, network: str = "off", name: Optional[str] = None, cpus: Optional[int] = None,
               memory_mb: Optional[int] = None, disk_gb: Optional[int] = None, platform: Optional[str] = None,
               idle_seconds: Optional[int] = None, lifetime_seconds: Optional[int] = None, keep: bool = False,
               timeout: float = 600) -> "Sandbox":
        """Makes a sandbox with a container image's files, such as node:22, and waits until it's ready.

        network: "off" (none at all) or "internet" (public addresses only, never this computer or its network).
        keep: outlive this program on the native engine. Fleet always uses idle_seconds without use (1800)
        or lifetime_seconds (43200). Sandbox.connect finds it again by its id or name.
        timeout: seconds to wait. An image's first use downloads it.
        """
        options = {"image": image, "network": network, "name": name, "cpus": cpus, "memoryMB": memory_mb, "diskGB": disk_gb,
                   "platform": platform, "idleSeconds": idle_seconds, "lifetimeSeconds": lifetime_seconds, "hold": not keep}
        body = {key: value for key, value in options.items() if value is not None}
        deadline = time.monotonic() + timeout
        if fleet_mode():
            answer = _fleet.create(_client, body, timeout)
        else:
            answer = _client.call("POST", "/sandboxes", body=body)
        box = cls(answer["id"])
        try:
            if not box._toolbox and not keep:
                box._hold = _Hold(box._path + "/hold")
                box._hold.start()
            while answer["state"] == "creating":
                left = deadline - time.monotonic()
                if left <= 0:
                    raise SandboxError(f"The sandbox wasn't ready after {timeout:g} seconds.")
                if box._toolbox:
                    answer = _fleet.wait_ready(_client, box._path, left)
                else:
                    answer = _client.call("GET", box._path, wait=max(1, min(WAIT, int(left))), again=True)
            if answer["state"] != "ready":
                raise SandboxError(answer.get("error") or answer.get("endReason") or f"The sandbox is {answer['state']}.")
        except BaseException:
            try:
                box.delete()
            except SandboxError:
                pass
            raise
        return box

    @classmethod
    def connect(cls, sandbox: str) -> "Sandbox":
        """A sandbox made elsewhere or with keep, by its id or name. It isn't tied to this program."""
        if fleet_mode():
            return cls(_fleet.connect(_client, sandbox))
        return cls(_client.call("GET", "/sandboxes/" + quote(sandbox, safe=""), again=True)["id"])

    @staticmethod
    def list() -> "list[dict[str, Any]]":
        """Sandboxes visible to this client, as info gives each."""
        if fleet_mode():
            return list(_fleet.sandboxes(_client))
        return _client.call("GET", "/sandboxes", again=True)

    def info(self) -> dict[str, Any]:
        answer = _client.call("GET", self._path, again=True)
        return _fleet.info(answer) if self._toolbox else answer

    def start(self, command: Union[str, Sequence[str]], *, cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
              user: Optional[str] = None, stdin: Optional[str] = None, timeout: int = 600,
              output_limit: Optional[int] = None) -> Command:
        """Starts a command and answers at once. See exec for what it takes."""
        return self._start(command, 0, cwd=cwd, env=env, user=user, stdin=stdin, timeout=timeout, output_limit=output_limit)

    def _start(self, command: Union[str, Sequence[str]], wait: int, *, cwd: Optional[str], env: Optional[Mapping[str, str]],
               user: Optional[str], stdin: Optional[str], timeout: int, output_limit: Optional[int]) -> Command:
        arguments = ["sh", "-c", command] if isinstance(command, str) else [str(part) for part in command]
        # The key lets a request whose answer was lost be sent again without running the command twice.
        request = {"command": arguments, "cwd": cwd, "env": dict(env) if env else None, "user": user, "stdin": stdin,
                   "timeoutSeconds": timeout, "outputLimit": output_limit, "idempotencyKey": uuid.uuid4().hex}
        if self._toolbox:
            process = _fleet.Process(_client, self._toolbox, request, wait)
            return Command(self._path, arguments, process.first, process)
        answer = _client.call("POST", self._path + "/exec", body={key: value for key, value in request.items() if value is not None},
                              wait=wait, again=True)
        return Command(self._path, arguments, answer)

    def exec(self, command: Union[str, Sequence[str]], *, cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
             user: Optional[str] = None, stdin: Optional[str] = None, timeout: int = 600, output_limit: Optional[int] = None,
             check: bool = False, on_stdout: Optional[Output] = None, on_stderr: Optional[Output] = None) -> Result:
        """Runs a command to its end. A list is a program and its arguments; a string is a line for sh.

        What it leaves running ends with it. It runs as the image's user in /workspace, unless user or cwd says otherwise.
        timeout: seconds, after which it's ended (state timedOut). check: raise CommandFailed unless it succeeds.
        output_limit: native engine only. Fleet manages its own log buffer.
        """
        wait = 0 if on_stdout or on_stderr else WAIT
        started = self._start(command, wait, cwd=cwd, env=env, user=user, stdin=stdin, timeout=timeout, output_limit=output_limit)
        try:
            result = started.wait(on_stdout, on_stderr)
        except BaseException:
            try:
                started._cancel()
            except SandboxError:
                pass
            raise
        if check and not result.ok:
            raise CommandFailed(started.command, result)
        return result

    def delete(self) -> None:
        """Ends the sandbox and deletes its files. Deleting one that's gone does nothing."""
        try:
            _client.call("DELETE", self._path, again=True)
        except SandboxError as error:
            if error.status not in (404, 410):
                raise
        finally:
            if self._hold:
                self._hold.close()

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *_: object) -> None:
        self.delete()
