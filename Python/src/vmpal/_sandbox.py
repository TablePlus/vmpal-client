from __future__ import annotations

import http.client
import math
import os
import posixpath
import socket
import tempfile
import threading
import time
import uuid
import weakref
from dataclasses import InitVar, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union
from urllib.parse import quote

from . import _archive, _fleet
from ._client import CHUNK, Client, SandboxError
from ._code import CodeMixin
from ._files import ExtendedFiles
from ._git import Git
from ._lifecycle import LifecycleMixin, VolumeMount, create_fields, deadline as lifecycle_deadline
from ._preview import Ports, SystemMetrics, get_metrics
from ._pty import PTYMixin

# Under the 30 to 100 s that proxies and MCP clients give an answer.
WAIT = 25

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

    def __init__(self, path: str, client: Client):
        super().__init__(name="vmpal-sandbox", daemon=True)
        self._client = client
        self._path = path
        self._closed = False
        self._socket: Optional[socket.socket] = None
        self._guard = threading.Lock()
        _holds.add(self)

    def _keep(self, connection: http.client.HTTPConnection) -> None:
        with self._guard:
            # HTTPConnection drops its socket reference when a Connection: close
            # response starts. The response keeps the stream open for heartbeats.
            self._socket = connection.sock
        if self._closed:  # close() raced with connect().
            self.close()

    def run(self) -> None:
        while not self._closed:
            try:
                connection, response = self._client.open("GET", self._path, {}, {}, 60, opened=self._keep)
                try:
                    if 400 <= response.status < 500:
                        return
                    while not self._closed and (line := response.readline()):
                        if b"ended" in line:
                            return
                finally:
                    response.close()
                    connection.close()
            except (OSError, http.client.HTTPException, SandboxError, ValueError, AttributeError):
                pass
            finally:
                with self._guard:
                    self._socket = None
            if not self._closed:
                time.sleep(0.5)

    def close(self) -> None:
        self._closed = True
        with self._guard:
            if self._socket is not None:
                try:
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def forget(self) -> None:
        """In a forked child, whose copy of the connection would keep the sandbox after the parent went."""
        self._closed = True
        # A vanished thread may have owned the lock. Never call shutdown here:
        # it would also cut off the parent's end of this shared connection.
        self._guard = threading.Lock()
        sock, self._socket = self._socket, None
        if sock is not None:
            descriptor = sock.detach()
            if descriptor >= 0:
                os.close(descriptor)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=lambda: [hold.forget() for hold in list(_holds)])


class Command:
    """A command that Sandbox.start started."""

    def __init__(self, path: str, command: list[str], answer: dict[str, Any], process: Optional[_fleet.Process] = None,
                 *, _client: Optional[Client] = None):
        self._client = _client or Client.current()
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
            self._take(self._client.call("GET", self._path, self._offsets, wait=wait, again=True))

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
                self._client.call("POST", self._path + "/cancel", again=True)

    def cancel(self) -> Result:
        """Ends it: SIGTERM, then SIGKILL 5 seconds later."""
        self._cancel()
        return self.wait()


class Computer:
    """Control a VM clone's desktop. Coordinates are pixels in the screenshot."""

    def __init__(self, sandbox_id: str, *, _client: Optional[Client] = None):
        self._client = _client or Client.current()
        self._path = "/sandboxes/" + _fleet.segment(sandbox_id) + "/computer" if sandbox_id.startswith("vm_") else None

    def _call(self, action: str, **fields: Any) -> Any:
        if not self._path:
            raise SandboxError("Computer Use requires a VM clone. Use Sandbox.create_from_vm().")
        # An input event can have taken effect even when its response was lost.
        result = self._client.call("POST", self._path, body={"action": action, **fields}, raw=action == "screenshot")
        if action not in ("screenshot", "tree") and (not isinstance(result, dict) or result.get("ok") is not True):
            raise SandboxError("VMPal could not apply the input.")
        return result

    def screenshot(self) -> bytes:
        """Return a PNG of the guest's display."""
        data = self._call("screenshot")
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise SandboxError("VMPal did not return a PNG screenshot.")
        return data

    def tree(self) -> dict[str, Any]:
        """Read the guest accessibility tree, where supported by VMPal Tools."""
        return self._call("tree")

    def click(self, x: int, y: int) -> None:
        self._call("click", x=x, y=y)

    def move(self, x: int, y: int) -> None:
        self._call("move", x=x, y=y)

    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None:
        """Scroll at (x, y) in wheel notches. Positive values scroll right and down."""
        self._call("scroll", x=x, y=y, deltaX=delta_x, deltaY=delta_y)

    def type(self, text: str) -> None:
        self._call("type", text=text)

    def press(self, key: str) -> None:
        """Press a key or chord, such as Enter or Ctrl+C."""
        self._call("press", key=key)


class Files(ExtendedFiles):
    """A sandbox's files. Its paths are absolute, or relative to /workspace."""

    def __init__(self, path: str, toolbox: Optional[str] = None, *, _client: Optional[Client] = None):
        self._client = _client or Client.current()
        self._path = path
        self._toolbox = toolbox

    def read(self, path: str) -> bytes:
        if self._toolbox:
            return b"".join(self._client.download(self._toolbox + "/files/download", {"path": _fleet.absolute(path)}))
        return b"".join(self._client.download(self._path + "/file", {"path": path}))

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        return self.read(path).decode(encoding)

    def write(self, path: str, content: Union[str, bytes]) -> None:
        """Writes a file, making its folders."""
        data = content.encode() if isinstance(content, str) else bytes(content)

        def write(send: Callable[[bytes], None]) -> None:
            for start in range(0, len(data), CHUNK):
                send(data[start:start + CHUNK])

        if self._toolbox:
            self._client.upload(self._toolbox + "/files/upload", {"path": _fleet.absolute(path), "atomic": "true"}, write, multipart=True)
        else:
            self._client.upload(self._path + "/file", {"path": path}, write)

    def upload(self, source: PathLike, destination: str = "/workspace") -> None:
        """Copy a directory's contents or one file. A file keeps its name in /workspace
        or a destination ending in /. Other destinations rename the file. Links stay links."""
        item = Path(source)
        if not item.exists():
            raise FileNotFoundError(f"There's nothing at {item} on this computer.")
        if item.is_dir():
            folder, name, item = destination, "", item.resolve()
        else:
            target = _fleet.absolute(destination) if self._toolbox else posixpath.normpath(posixpath.join("/workspace", destination))
            into = destination == "/workspace" or destination.endswith("/")
            folder, name = (target, item.absolute().name) if into else posixpath.split(target)
            if not name:
                raise ValueError("destination names a file, or a folder with / at its end.")
            item = item.resolve()
        if self._toolbox:
            _fleet.upload(self._client, self._toolbox, item, folder, name)
        else:
            self._client.upload(self._path + "/archive", {"path": folder}, lambda send: _archive.pack(item, name, send))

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
                _fleet.download(self._client, self._toolbox, source, folder)
            else:
                _archive.unpack(self._client.download(self._path + "/archive", {"path": source}), folder)
            items = list(folder.iterdir())
            if len(items) != 1:
                raise SandboxError(f"The sandbox's archive of {source} wasn't one item. Nothing was copied.")
            _archive.merge(items[0], parent / target.name if target.name else target.absolute())


@dataclass
class Sandbox(LifecycleMixin, CodeMixin, PTYMixin):
    """A disposable sandbox. A with statement deletes it at the block's end.
    VM clones and Fleet sandboxes use idle limits instead of a program lifetime hold."""

    id: str
    _hold: Optional[_Hold] = field(default=None, repr=False)
    _vm: InitVar[bool] = False
    _bound: InitVar[Optional[Client]] = None

    def __post_init__(self, _vm: bool, _bound: Optional[Client]) -> None:
        self._client = _bound or Client.current()
        # VM clones use the native command and file routes even behind a client key.
        identifier = _fleet.segment(self.id)
        toolbox = not _vm and not self.id.startswith("vm_") and self._client.keyed
        self._toolbox = "/toolbox/" + identifier if toolbox else None
        self._path = "/sandboxes/" + identifier
        self.files = Files(self._path, self._toolbox, _client=self._client)
        self.computer = Computer(self.id, _client=self._client)
        self.git = Git(self._client, self._toolbox)
        self.ports = Ports(self._client, self._path, self._toolbox)

    def update_env(self, env: Mapping[str, str] | None = None, *, unset: Sequence[str] = ()) -> None:
        """Change defaults for future processes. Existing terminals and interpreters stay unchanged.

        Unsetting an override restores the image's value, if present.
        """
        if not self._toolbox:
            raise SandboxError("Environment updates require a Linux image with a Settings or Fleet client key.")
        self._client.call("POST", self._toolbox + "/env", body=_fleet.env_update(env, unset))

    def metrics(self) -> SystemMetrics:
        """Read current CPU, memory and disk usage for a keyed Linux image."""
        return get_metrics(self._client, self._toolbox)

    @classmethod
    def create(cls, image: str, *, network: str = "off", name: Optional[str] = None, cpus: Optional[int] = None,
               memory_mb: Optional[int] = None, disk_gb: Optional[int] = None, platform: Optional[str] = None,
               idle_seconds: Optional[int] = None, lifetime_seconds: Optional[int] = None, keep: bool = False,
               timeout: float = 600, allow_domains: Sequence[str] = (), secrets: Sequence[str] = (),
               persistent: bool = False, wake_on_request: bool = False, on_timeout: Optional[str] = None,
               on_idle_timeout: Optional[str] = None, volumes: Sequence[VolumeMount] = (),
               env: Optional[Mapping[str, str]] = None, labels: Optional[Mapping[str, str]] = None,
               user: Optional[str] = None) -> "Sandbox":
        """Makes a sandbox with a container image's files, such as node:22, and waits until it's ready.

        network: "off" (none at all) or "internet" (public addresses only, never this computer or its network).
        allow_domains: limit HTTP(S) to these domains with a local or Fleet client key.
        secrets: host variable names to use through the HTTPS gateway. Requires allow_domains.
        keep: outlive this program on the native engine. Fleet always uses idle_seconds without use (1800)
        or lifetime_seconds (43200). Sandbox.connect finds it again by its id or name.
        persistent: keep a disk across stop and boot with a Settings or Fleet key.
        wake_on_request: start a persistent sandbox when it receives a request.
        on_timeout and on_idle_timeout: stop, pause or delete. Pause requires an unmounted persistent disk.
        volumes: one named volume mounted at /mnt/<name> on a local Mac or Linux host.
        timeout: seconds to wait. An image's first use downloads it.
        """
        options: dict[str, Any] = {
            "image": image, "network": network, "name": name, "cpus": cpus, "memoryMB": memory_mb, "diskGB": disk_gb,
            "platform": platform, "idleSeconds": idle_seconds, "lifetimeSeconds": lifetime_seconds, "hold": not keep,
        }
        body = {key: value for key, value in options.items() if value is not None}
        deadline = lifecycle_deadline(timeout)
        client = Client.current()
        policy = _fleet.policy(client, allow_domains, secrets, network)
        extra = create_fields(client, persistent=persistent, volumes=volumes, wake_on_request=wake_on_request,
                              on_timeout=on_timeout, on_idle_timeout=on_idle_timeout, env=env, labels=labels, user=user)
        if client.keyed:
            answer = _fleet.create(client, body, timeout, policy, extra)
        else:
            answer = client.call("POST", "/sandboxes", body=body)
        return cls._wait_ready(client, answer, deadline, timeout, keep=keep)

    @classmethod
    def create_from_vm(cls, vm: str, *, source_location: Optional[str] = None, location: Optional[str] = None,
                       computer: Optional[str] = None, timeout: float = 600, allow_domains: Sequence[str] = (),
                       secrets: Sequence[str] = ()) -> "Sandbox":
        """Clone a VM by name, ID or absolute .vmpal path and wait for it to start.

        source_location and location are the source and destination folders on the host.
        computer selects a Fleet computer. Set VMPAL_V1_API_URL and VMPAL_API_KEY together
        for a local client or Fleet. Clones start offline by default. With a client key,
        allow_domains enables HTTP(S) access to listed domains and secrets names the host
        credentials to use. Delete the clone when done or let its idle limit expire.
        """
        if not isinstance(vm, str) or not vm.strip():
            raise SandboxError("Specify a VM name, ID or .vmpal path.")
        if not math.isfinite(timeout) or timeout <= 0:
            raise SandboxError("timeout must be positive.")
        client = Client.current()
        options = {"vm": vm, "sourceLocation": source_location, "location": location, "computer": computer,
                   "idempotency_key": str(uuid.uuid4()), **_fleet.policy(client, allow_domains, secrets)}
        body = {key: value for key, value in options.items() if value is not None}
        deadline = time.monotonic() + timeout
        answer = client.call("POST", "/sandboxes/from-vm", body=body, timeout=min(timeout, 60), again=True)
        return cls._wait_ready(client, answer, deadline, timeout, keep=True, vm=True)

    @classmethod
    def _wait_ready(cls, client: Client, answer: dict[str, Any], deadline: float, timeout: float, *,
                    keep: bool, vm: bool = False) -> "Sandbox":
        box = cls(answer["id"], _vm=vm, _bound=client)
        try:
            if not box._toolbox and not keep:
                box._hold = _Hold(box._path + "/hold", client)
                box._hold.start()
            while answer["state"] == "creating":
                left = deadline - time.monotonic()
                if left <= 0:
                    raise SandboxError(f"The sandbox wasn't ready after {timeout:g} seconds.")
                if box._toolbox:
                    answer = _fleet.wait_ready(client, box._path, left)
                else:
                    answer = client.call("GET", box._path, wait=max(1, min(WAIT, int(left))), again=True)
                if answer.get("id") != box.id:
                    raise SandboxError("VMPal returned a different sandbox ID.")
            if answer["state"] != "ready":
                message = answer.get("error") or answer.get("endReason") or f"The sandbox is {answer['state']}."
                raise SandboxError(client.redacted(str(message)))
        except BaseException as error:
            box._cleanup_startup(error)
            raise
        return box

    def _cleanup_startup(self, error: BaseException) -> None:
        try:
            self.delete()
        except SandboxError as cleanup:
            raise error from cleanup

    def fork(self, name: Optional[str] = None, *, timeout: float = 600) -> "Sandbox":
        """Copy a persistent disk without memory. A stopped or paused source yields a stopped child."""
        until = lifecycle_deadline(timeout)
        reply = self._fork_request(name, timeout)
        child = type(self)(reply["id"], _bound=self._client)
        try:
            if reply.get("status") not in ("running", "stopped"):
                child._wait_for("ready", until)
        except BaseException as error:
            child._cleanup_startup(error)
            raise
        return child

    @classmethod
    def connect(cls, sandbox: str) -> "Sandbox":
        """A sandbox made elsewhere or with keep, by its id or name. It isn't tied to this program."""
        client = Client.current()
        if client.keyed:
            return cls(_fleet.connect(client, sandbox), _bound=client)
        return cls(client.call("GET", "/sandboxes/" + quote(sandbox, safe=""), again=True)["id"], _bound=client)

    @staticmethod
    def list() -> "list[dict[str, Any]]":
        """Sandboxes visible to this client, as info gives each."""
        client = Client.current()
        if client.keyed:
            return list(_fleet.sandboxes(client))
        return client.call("GET", "/sandboxes", again=True)

    def info(self) -> dict[str, Any]:
        answer = self._client.call("GET", self._path, again=True)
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
            process = _fleet.Process(self._client, self._toolbox, request, wait)
            return Command(self._path, arguments, process.first, process, _client=self._client)
        answer = self._client.call("POST", self._path + "/exec", body={key: value for key, value in request.items() if value is not None},
                              wait=wait, again=True)
        return Command(self._path, arguments, answer, _client=self._client)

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
            self._client.call("DELETE", self._path, again=True)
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
