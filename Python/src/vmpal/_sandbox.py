from __future__ import annotations

import http.client
import os
import posixpath
import re
import socket
import tempfile
import threading
import time
import uuid
import weakref
from contextlib import closing
from dataclasses import InitVar, dataclass, field
from functools import wraps
from pathlib import Path
from types import MethodType
from typing import Any, Callable, Concatenate, Generic, Iterable, Mapping, Optional, ParamSpec, Sequence, TypeVar, Union
from urllib.parse import quote

from . import _archive, _build, _fleet
from ._build import BuildResult
from ._matrix import MatrixResult, MatrixTarget, run_matrix
from ._client import CHUNK, Client, SandboxError, Transfer
from ._code import CodeMixin
from ._computer import Computer
from ._linux_desktop import DesktopStatus, desktop_action
from ._files import ExtendedFiles
from ._git import Git
from ._lifecycle import LifecycleMixin, StorageOperations, VolumeMount, create_fields, deadline as lifecycle_deadline
from ._preview import Ports, SystemMetrics, get_metrics
from ._policy import ProjectOperations
from ._browser import BrowserMixin
from ._process import Processes, Terminals
from ._discovery import DiscoveryMixin, DiscoveryOperations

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

    def upload(self, source: PathLike, destination: str = "/workspace", *,
               on_progress: Callable[[int], None] | None = None, cancel: Callable[[], bool] | None = None) -> None:
        """Copy a directory's contents or one file. A file keeps its name in /workspace
        or a destination ending in /. Other destinations rename the file. Links stay links.

        on_progress receives cumulative bytes sent, including tar data on archive routes.
        Return true from cancel to raise concurrent.futures.CancelledError between chunks.
        """
        transfer = Transfer(on_progress, cancel)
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
            _fleet.upload(self._client, self._toolbox, item, folder, name, transfer)
        else:
            self._client.upload(self._path + "/archive", {"path": folder}, lambda send: _archive.pack(item, name, send),
                                transfer=transfer)

    def download(self, source: str, destination: PathLike, *, on_progress: Callable[[int], None] | None = None,
                 cancel: Callable[[], bool] | None = None) -> None:
        """Copy one file or merge a directory's contents, replacing only matching files.

        on_progress receives cumulative bytes received, including tar data on archive routes.
        Return true from cancel to raise concurrent.futures.CancelledError before the merge.
        """
        transfer = Transfer(on_progress, cancel)
        target = Path(destination)
        parent = target.absolute().parent
        parent.mkdir(parents=True, exist_ok=True)
        # Beside the destination, so the last step is a move on the same drive.
        with tempfile.TemporaryDirectory(prefix=".vmpal-copy-", dir=parent, ignore_cleanup_errors=True) as staging:
            folder = Path(staging)
            if self._toolbox:
                _fleet.download(self._client, self._toolbox, source, folder, transfer)
            else:
                with closing(self._client.download(self._path + "/archive", {"path": source}, transfer=transfer)) as chunks:
                    _archive.unpack(chunks, folder)
            items = list(folder.iterdir())
            if len(items) != 1:
                raise SandboxError(f"The sandbox's archive of {source} wasn't one item. Nothing was copied.")
            transfer.check()
            _archive.merge(items[0], parent / target.name if target.name else target.absolute())


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class _Operations(StorageOperations, DiscoveryOperations, ProjectOperations):
    _client: Client
    _history: _build.History
    _sandbox: type[Sandbox]

    def run_matrix(self, command: Sequence[str], targets: Sequence[MatrixTarget], *,
                   parallelism: int = 3, timeout: int = 600) -> list[MatrixResult]:
        """Test fresh sandbox copies in parallel. Results and errors stay in target order."""
        return run_matrix(self, command, targets, parallelism, timeout)

    def build_image(self, dockerfile: str, *, files: Mapping[str, str | bytes] | None = None,
                    platform: str | None = None, timeout: float = 600, on_log: Callable[[str], None] | None = None,
                    network: str = "off", fleet_name: str | None = None) -> BuildResult:
        """Build from explicit files. Set fleet_name to send the archive to a Fleet computer.

        Dockerfile steps have networking off by default. Set network="internet" to enable it.
        Use list_builds() for logs after a build error. Build output can contain secrets.
        """
        return _build.build(self._client, self._history, dockerfile, files, platform, timeout, on_log, network, fleet_name)

    def create_from_build(self, dockerfile: str, *, files: Mapping[str, str | bytes] | None = None,
                          platform: str | None = None, build_timeout: float = 600,
                          on_log: Callable[[str], None] | None = None, build_network: str = "off",
                          fleet_name: str | None = None,
                          idempotency_key: str | None = None, **create_options: Any) -> "Sandbox":
        """Build locally or with fleet_name, then create a sandbox by immutable image ID using the same client.

        build_network and build_timeout affect only the build. The other options go to create().
        """
        def build() -> BuildResult:
            return _build.build(self._client, self._history, dockerfile, files, platform, build_timeout, on_log, build_network, fleet_name)

        return self._create("", build, platform=platform, idempotency_key=idempotency_key, **create_options)

    def list_builds(self, image_id: str = "") -> list[BuildResult]:
        """Get up to 20 recent attempts from this client, optionally filtered by image ID."""
        return self._history.list_builds(image_id)

    def clear_builds(self) -> None:
        """Clear this client's build history. Images and existing sandbox handles are unchanged."""
        self._history.clear()

    def create(self, image: str, *, network: str = "off", name: Optional[str] = None, cpus: Optional[int] = None,
               memory_mb: Optional[int] = None, disk_gb: Optional[int] = None, platform: Optional[str] = None,
               idle_seconds: Optional[int] = None, lifetime_seconds: Optional[int] = None, keep: bool = False,
               timeout: float = 600, allow_domains: Sequence[str] = (), secrets: Sequence[str] = (),
               persistent: bool = False, wake_on_request: bool = False, on_timeout: Optional[str] = None,
               on_idle_timeout: Optional[str] = None, volumes: Sequence[VolumeMount] = (),
               env: Optional[Mapping[str, str]] = None, labels: Optional[Mapping[str, str]] = None,
               user: Optional[str] = None, wait: bool = True, capacity_retry: float = 0,
               retry_cancel: threading.Event | None = None, idempotency_key: str | None = None) -> "Sandbox":
        """Makes a sandbox with a container image's files, such as node:22, and waits until it's ready.

        network: "off" (none at all) or "internet" (public addresses only, never this computer or its network).
        allow_domains: limit HTTP(S) to these domains with a local or Fleet client key.
        secrets: host variable names to use through the HTTPS gateway. Requires allow_domains.
        keep: outlive this program on the native engine. Fleet always uses idle_seconds without use (1800)
        or lifetime_seconds (43200). Sandbox.connect finds it again by its id or name.
        persistent: keep a disk across stop and boot with a Settings or Fleet key.
        wake_on_request: start a persistent sandbox when it receives a request.
        on_timeout and on_idle_timeout: stop, pause or delete. Pause requires an unmounted persistent disk.
        volumes: one named volume mounted at /mnt/<name> on a local host.
        wait: set False to return once accepted. Call box.wait() before use.
        timeout: seconds to wait. An image's first use downloads it.
        capacity_retry: seconds to retry a capacity refusal within timeout. Settings or Fleet only.
        retry_cancel: set this event to stop retrying and return the capacity error.
        idempotency_key: reuse a key for retries of the same create request (Settings or Fleet).
        """
        return self._create(image, None, network=network, name=name, cpus=cpus, memory_mb=memory_mb,
                           disk_gb=disk_gb, platform=platform, idle_seconds=idle_seconds, lifetime_seconds=lifetime_seconds,
                           keep=keep, timeout=timeout, allow_domains=allow_domains, secrets=secrets, persistent=persistent,
                           wake_on_request=wake_on_request, on_timeout=on_timeout, on_idle_timeout=on_idle_timeout,
                           volumes=volumes, env=env, labels=labels, user=user, wait=wait, capacity_retry=capacity_retry,
                           retry_cancel=retry_cancel, idempotency_key=idempotency_key)

    def _create(self, image: str, build: Callable[[], BuildResult] | None, /, *,
               network: str = "off", name: Optional[str] = None, cpus: Optional[int] = None,
               memory_mb: Optional[int] = None, disk_gb: Optional[int] = None, platform: Optional[str] = None,
               idle_seconds: Optional[int] = None, lifetime_seconds: Optional[int] = None, keep: bool = False,
               timeout: float = 600, allow_domains: Sequence[str] = (), secrets: Sequence[str] = (),
               persistent: bool = False, wake_on_request: bool = False, on_timeout: Optional[str] = None,
               on_idle_timeout: Optional[str] = None, volumes: Sequence[VolumeMount] = (),
               env: Optional[Mapping[str, str]] = None, labels: Optional[Mapping[str, str]] = None,
               user: Optional[str] = None, wait: bool = True, capacity_retry: float = 0,
               retry_cancel: threading.Event | None = None, idempotency_key: str | None = None) -> "Sandbox":
        client = self._client
        if idempotency_key is not None:
            if not client.keyed:
                raise SandboxError("idempotency_key for an image requires a Settings or Fleet key.")
            if not isinstance(idempotency_key, str) or not re.fullmatch(r"[!-~]{1,512}", idempotency_key):
                raise SandboxError("Use 1 to 512 visible ASCII characters without spaces for idempotency_key.")
        options: dict[str, Any] = {
            "idempotency_key": idempotency_key,
            "image": image, "network": network, "name": name, "cpus": cpus, "memoryMB": memory_mb, "diskGB": disk_gb,
            "platform": platform, "idleSeconds": idle_seconds, "lifetimeSeconds": lifetime_seconds, "hold": not keep,
        }
        body = {key: value for key, value in options.items() if value is not None}
        deadline = lifecycle_deadline(timeout)
        client.validate_retry(capacity_retry, retry_cancel)
        policy = _fleet.policy(client, allow_domains, secrets, network)
        extra = create_fields(client, persistent=persistent, volumes=volumes, wake_on_request=wake_on_request,
                              on_timeout=on_timeout, on_idle_timeout=on_idle_timeout, env=env, labels=labels, user=user)
        result = None
        if build is not None:
            # Bind and validate create options before running any Dockerfile steps.
            if network not in ("off", "internet"):
                raise SandboxError('network must be "off" or "internet".')
            if name is not None and not isinstance(name, str):
                raise SandboxError("name must be a string.")
            if not isinstance(keep, bool) or not isinstance(wait, bool):
                raise SandboxError("keep and wait must be booleans.")
            for key, value in (("cpus", cpus), ("memory_mb", memory_mb), ("disk_gb", disk_gb),
                               ("idle_seconds", idle_seconds), ("lifetime_seconds", lifetime_seconds)):
                if value is not None and (type(value) is not int or value < 0):
                    raise SandboxError(f"{key} must be a nonnegative integer.")
            result = build()
            body["image"] = result.image_id
            deadline = lifecycle_deadline(timeout)  # The build has its own deadline.
        if client.keyed:
            answer = _fleet.create(client, body, timeout, policy, extra, deadline, capacity_retry, retry_cancel)
        else:
            answer = client.call("POST", "/sandboxes", body=body)
        box = self._wait_ready(answer, deadline, timeout, keep=keep, wait=wait)
        if result is not None:
            box._build_log = result.logs
        return box

    def create_from_vm(self, vm: str, *, source_location: Optional[str] = None, location: Optional[str] = None,
                       computer: Optional[str] = None, timeout: float = 600, allow_domains: Sequence[str] = (),
                       secrets: Sequence[str] = (), wait: bool = True, capacity_retry: float = 0,
                       retry_cancel: threading.Event | None = None, idempotency_key: str | None = None) -> "Sandbox":
        """Clone a VM by name, ID or absolute .vmpal path and wait for it to start.

        With wait=False, call box.wait() before using the clone.
        source_location and location are the source and destination folders on the host.
        computer selects a Fleet computer. Set VMPAL_V1_API_URL and VMPAL_API_KEY together
        for a local client or Fleet. Clones start offline by default. On a Mac host with a client key,
        allow_domains enables HTTP(S) access to listed domains and secrets names the host
        credentials to use. Delete the clone when done or let its idle limit expire.
        idempotency_key: reuse a hyphenated UUID for retries of the same clone request.
        capacity_retry: seconds to retry after capacity refusals with a Settings or Fleet key.
        retry_cancel: set this event to stop retrying and return the capacity error.
        """
        if not isinstance(vm, str) or not vm.strip():
            raise SandboxError("Specify a VM name, ID or .vmpal path.")
        deadline = lifecycle_deadline(timeout)
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not re.fullmatch(
                r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", idempotency_key)):
            raise SandboxError("Use a hyphenated UUID for a VM clone idempotency_key.")
        client = self._client
        options = {"vm": vm, "sourceLocation": source_location, "location": location, "computer": computer,
                   "idempotency_key": idempotency_key or str(uuid.uuid4()), **_fleet.policy(client, allow_domains, secrets)}
        body = {key: value for key, value in options.items() if value is not None}
        answer = client.submit_create("/sandboxes/from-vm", body, deadline, capacity_retry, retry_cancel)
        return self._wait_ready(answer, deadline, timeout, keep=True, vm=True, wait=wait)

    def _wait_ready(self, answer: dict[str, Any], deadline: float, timeout: float, *,
                    keep: bool, wait: bool, vm: bool = False) -> "Sandbox":
        client = self._client
        box = self._sandbox(answer["id"], _vm=vm, _bound=self)
        try:
            if not box._toolbox and not keep:
                box._hold = _Hold(box._path + "/hold", client)
                box._hold.start()
            if not wait and answer["state"] == "creating":
                return box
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

    def connect(self, sandbox: str) -> "Sandbox":
        """A sandbox made elsewhere or with keep, by its id or name. It isn't tied to this program."""
        client = self._client
        if client.keyed:
            return self._sandbox(_fleet.connect(client, sandbox), _bound=self)
        return self._sandbox(client.call("GET", "/sandboxes/" + quote(sandbox, safe=""), again=True)["id"], _bound=self)

    def list(self) -> "list[dict[str, Any]]":
        """Sandboxes visible to this client, as info gives each."""
        client = self._client
        if client.keyed:
            return list(_fleet.sandboxes(client))
        return client.call("GET", "/sandboxes", again=True)


class SandboxClient(_Operations):
    """Bind all operations to one endpoint, including those run by worker threads.

    Use url and api_key for Settings or Fleet, socket for a native engine, or
    no arguments to capture the current environment. Build history is private
    to this client.
    """

    __slots__ = ()

    def __init__(self, *, url: str | None = None, api_key: str | None = None, socket: PathLike | None = None):
        super().__init__(Client.bind(url, api_key, socket), _build.History(), Sandbox)


_default_history = _build.History()
_P = ParamSpec("_P")
_R = TypeVar("_R")


class _Shortcut(Generic[_P, _R]):
    """Share a client's typed API with Sandbox. Only class calls read the environment."""

    def __init__(self, method: Callable[Concatenate[_Operations, _P], _R]):
        @wraps(method)
        def invoke(target: Sandbox | type[Sandbox], *args: _P.args, **kwargs: _P.kwargs) -> _R:
            origin = _Operations(Client.current(), _default_history, target) if isinstance(target, type) else target._origin
            return method(origin, *args, **kwargs)

        self._invoke = invoke

    def __get__(self, box: Sandbox | None, owner: type[Sandbox]) -> Callable[_P, _R]:
        return MethodType(self._invoke, owner if box is None else box)


@dataclass
class Sandbox(LifecycleMixin, CodeMixin, BrowserMixin, DiscoveryMixin):
    """A disposable sandbox. A with statement deletes it at the block's end.
    VM clones and Fleet sandboxes use idle limits instead of a program lifetime hold."""

    id: str
    _hold: Optional[_Hold] = field(default=None, repr=False)
    _vm: InitVar[bool] = False
    _bound: InitVar[Client | _Operations | None] = None

    def __post_init__(self, _vm: bool, _bound: Client | _Operations | None) -> None:
        self._origin = (_bound if isinstance(_bound, _Operations)
                        else _Operations(_bound or Client.current(), _default_history, type(self)))
        self._client = self._origin._client
        self._build_log = ""
        # VM clones use the native command and file routes even behind a client key.
        identifier = _fleet.segment(self.id)
        toolbox = not _vm and not self.id.startswith("vm_") and self._client.keyed
        self._toolbox = "/toolbox/" + identifier if toolbox else None
        self._path = "/sandboxes/" + identifier
        self.files = Files(self._path, self._toolbox, _client=self._client)
        self.computer = Computer(self.id, _client=self._client)
        self.git = Git(self._client, self._toolbox)
        self.ports = Ports(self._client, self._path, self._toolbox)
        self.process = Processes(self._client, self._toolbox)
        self.pty = Terminals(self._client, self._toolbox)

    def start_desktop(self) -> DesktopStatus:
        """Start or reuse an X display. The image needs Xvfb, xdotool and scrot."""
        return desktop_action(self._client, self._path, "startDesktop")

    def desktop_status(self) -> DesktopStatus:
        """Inspect the Linux display without starting it."""
        return desktop_action(self._client, self._path, "desktopStatus")

    def stop_desktop(self) -> DesktopStatus:
        """Stop the Linux display and disconnect its graphical applications."""
        return desktop_action(self._client, self._path, "stopDesktop")

    create = _Shortcut(_Operations.create)
    run_matrix = _Shortcut(_Operations.run_matrix)
    create_from_vm = _Shortcut(_Operations.create_from_vm)
    create_from_build = _Shortcut(_Operations.create_from_build)
    build_image = _Shortcut(_Operations.build_image)
    list_builds = _Shortcut(_Operations.list_builds)
    clear_builds = _Shortcut(_Operations.clear_builds)
    connect = _Shortcut(_Operations.connect)
    list = _Shortcut(_Operations.list)
    search = _Shortcut(_Operations.search)
    search_all = _Shortcut(_Operations.search_all)
    find_by_name = _Shortcut(_Operations.find_by_name)
    batch_wait = _Shortcut(_Operations.batch_wait)
    list_images = _Shortcut(_Operations.list_images)
    get_image = _Shortcut(_Operations.get_image)
    delete_image = _Shortcut(_Operations.delete_image)
    create_volume = _Shortcut(_Operations.create_volume)
    list_volumes = _Shortcut(_Operations.list_volumes)
    get_volume = _Shortcut(_Operations.get_volume)
    delete_volume = _Shortcut(_Operations.delete_volume)
    current_api_key = _Shortcut(_Operations.current_api_key)
    list_project_secrets = _Shortcut(_Operations.list_project_secrets)
    get_project_secret = _Shortcut(_Operations.get_project_secret)
    set_project_secret = _Shortcut(_Operations.set_project_secret)
    delete_project_secret = _Shortcut(_Operations.delete_project_secret)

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

    def build_logs(self) -> str:
        """Return this handle's build output, or an empty string for unrelated handles."""
        return self._build_log

    def _cleanup_startup(self, error: BaseException) -> None:
        try:
            self.delete()
        except SandboxError as cleanup:
            raise error from cleanup

    def fork(self, name: Optional[str] = None, *, timeout: float = 600) -> "Sandbox":
        """Copy a persistent disk without memory. A stopped or paused source yields a stopped child."""
        until = lifecycle_deadline(timeout)
        reply = self._fork_request(name, timeout)
        child = type(self)(reply["id"], _bound=self._origin)
        try:
            if reply.get("status") not in ("running", "stopped"):
                child._wait_for("ready", until)
        except BaseException as error:
            child._cleanup_startup(error)
            raise
        return child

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
        """Delete the sandbox and wait up to 60 seconds for its volumes to detach. Safe to repeat."""
        until = lifecycle_deadline(60)
        try:
            status, reply = self._client.call("DELETE", self._path, again=True, with_status=True,
                                              deadline=until if self._client.keyed else None)
            if not isinstance(reply, dict):
                raise SandboxError("Invalid deletion response from VMPal.")
            if reply.get("id", self.id) != self.id:
                raise SandboxError("VMPal returned a different sandbox ID.")
            if self._client.keyed and (status == 202 or reply.get("status") == "deleting"):
                self._wait_for("deleted", until)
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
