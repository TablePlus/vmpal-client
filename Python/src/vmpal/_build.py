"""Build local and Fleet VMPal images from an explicitly supplied in-memory context."""

from __future__ import annotations

import http.client
import io
import json
import math
import os
import re
import socket
import sys
import tarfile
import threading
import time
import unicodedata
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Literal, Mapping
from urllib.parse import urlencode

from ._client import Client, SandboxError, VMPalNotRunning, _UnixConnection

_CONTEXT_LIMIT = 16 << 20
_LOG_LIMIT = 64 << 10
_EVENT_LIMIT = 1 << 20
_FLEET_IMAGE_ID = re.compile(r"vmpal-image-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")


@dataclass(frozen=True, slots=True)
class BuildResult:
    """One build. Logs may contain sensitive output from Dockerfile steps."""

    id: str
    image_id: str
    status: Literal["ready", "failed"]
    logs: str = field(repr=False)
    truncated: bool
    started_at: str
    duration_ms: int


class History:
    """The last 20 completed attempts for one client, newest first."""

    def __init__(self) -> None:
        self._history: deque[BuildResult] = deque(maxlen=20)
        self._lock = threading.Lock()

    def list_builds(self, image_id: str) -> list[BuildResult]:
        if not isinstance(image_id, str) or (image_id and not (_IMAGE_ID.fullmatch(image_id) or _FLEET_IMAGE_ID.fullmatch(image_id))):
            raise SandboxError("Use a full sha256 digest or a Fleet image ID.")
        with self._lock:
            return [item for item in self._history if not image_id or item.image_id == image_id]

    def clear(self) -> None:
        with self._lock:
            self._history.clear()

    def record(self, result: BuildResult) -> None:
        with self._lock:
            self._history.appendleft(result)


def _context(dockerfile: str, files: Mapping[str, str | bytes] | None) -> bytes:
    if not isinstance(dockerfile, str) or len(dockerfile) > 1 << 20 or not dockerfile.strip() or "\0" in dockerfile:
        raise SandboxError("Specify a nonempty Dockerfile up to 1 MiB without NUL characters.")
    if files is not None and (not isinstance(files, Mapping) or len(files) > 1024):
        raise SandboxError("Specify up to 1024 build files as a mapping of relative paths to text or bytes.")

    out = io.BytesIO()
    remaining = _CONTEXT_LIMIT
    names = {"Dockerfile"}
    directories: set[str] = set()
    try:
        with tarfile.open(mode="w", fileobj=out, format=tarfile.USTAR_FORMAT, encoding="utf-8", errors="strict") as archive:
            def add(name: str, value: str | bytes) -> None:
                nonlocal remaining
                if not isinstance(value, (bytes, str)):
                    raise SandboxError("Build files must contain text or bytes.")
                if len(value) > remaining:
                    raise SandboxError("The build context exceeds 16 MiB.")
                data = value.encode() if isinstance(value, str) else value
                if name == "Dockerfile" and len(data) > 1 << 20:
                    raise SandboxError("The Dockerfile exceeds 1 MiB.")
                remaining -= len(data)
                if remaining < 0:
                    raise SandboxError("The build context exceeds 16 MiB.")
                member = tarfile.TarInfo(name)
                member.mode, member.size = 0o644, len(data)
                archive.addfile(member, io.BytesIO(data))

            add("Dockerfile", dockerfile)
            for name, value in (files or {}).items():
                if not isinstance(name, str) or len(name) > 100 or len(name.encode()) > 100:
                    raise SandboxError("Use relative build paths up to 100 UTF-8 bytes.")
                parts = name.split("/")
                if (parts[0].casefold() == "dockerfile" or any(part in ("", ".", "..") for part in parts)
                        or any(ch in "\\:" or unicodedata.category(ch) == "Cc" for ch in name)):
                    raise SandboxError("Use safe relative POSIX paths. Dockerfile is reserved.")
                parents = {"/".join(parts[:i]) for i in range(1, len(parts))}
                if name in directories or name in names or not names.isdisjoint(parents):
                    raise SandboxError("A build path cannot be both a file and a directory.")
                names.add(name)
                directories.update(parents)
                add(name, value)
    except UnicodeError:
        raise SandboxError("Use valid UTF-8 for the Dockerfile, paths and text files.") from None
    return out.getvalue()


class _BuildLog:
    def __init__(self, client: Client, callback: Callable[[str], None] | None):
        self.client = client
        self.callback = callback
        self.tail = bytearray()
        self.truncated = False

    def append(self, text: str) -> None:
        safe = self.client.redacted(text)
        self.tail.extend(safe.encode("utf-8", "replace"))
        if len(self.tail) > _LOG_LIMIT:
            del self.tail[:-_LOG_LIMIT]
            self.truncated = True
        if self.callback is not None:
            self.callback(safe)

    def contents(self) -> str:
        # Also redact credentials spanning multiple stream events. Keep the
        # byte limit even when a replacement is longer than the original.
        data = self.client.redacted(self.tail.decode("utf-8", "ignore")).encode("utf-8", "replace")
        if len(data) > _LOG_LIMIT:
            self.truncated = True
        return data[-_LOG_LIMIT:].decode("utf-8", "ignore")


def _event(line: bytes) -> dict:
    try:
        item = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        item = None
    if not isinstance(item, dict):
        raise SandboxError("Invalid JSON response from the local build engine.")
    return item


def _stream(response: http.client.HTTPResponse, log: _BuildLog, deadline: float) -> str:
    image_id = ""
    while True:
        line = response.readline(_EVENT_LIMIT + 1)
        if time.monotonic() >= deadline:
            raise TimeoutError()
        if not line:
            break
        if len(line) > _EVENT_LIMIT:
            raise SandboxError("A build output event exceeded 1 MiB.")
        if not line.strip():
            continue
        item = _event(line)
        if "stream" in item:
            if not isinstance(item["stream"], str):
                raise SandboxError("Invalid build output.")
            log.append(item["stream"])
        if "errorDetail" in item or "error" in item:
            detail = item.get("errorDetail")
            message = detail.get("message") if isinstance(detail, dict) else None
            if not isinstance(message, str) or not message:
                message = item.get("error")
            if isinstance(message, str) and message:
                log.append(message)
            raise SandboxError("Image build failed. Call list_builds() on the same client for the build log.")
        if "aux" in item:
            aux = item["aux"]
            value = aux.get("ID") if isinstance(aux, dict) else None
            if not isinstance(value, str) or not _IMAGE_ID.fullmatch(value) or (image_id and value != image_id):
                raise SandboxError("Invalid image ID in the build response.")
            image_id = value
    if not image_id or response.length:
        raise SandboxError("The build ended without a complete image response.")
    return image_id


def _build(path: str, target: str, data: bytes, log: _BuildLog, deadline: float) -> str:
    # Keep both requests on the verified file descriptor. Never let http.client
    # reconnect underneath the check or send the sandbox client's headers.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    connection = _UnixConnection(path, remaining)
    connection.auto_open = False
    try:
        connection.connect()
        sock = connection.sock

        def expire() -> None:
            # Bound the whole request even if a peer keeps a partial line open.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(max(0, deadline - time.monotonic()), expire)
        timer.daemon = True
        timer.start()
        try:
            connection.request("GET", "/version")
            with connection.getresponse() as response:
                version = response.read(65537)
                if (response.status != 200 or len(version) > 65536 or _event(version).get("GitCommit") != "vmpal"
                        or connection.sock is not sock or response.length):
                    raise SandboxError("Image builds require the local VMPal container engine.")
            if time.monotonic() >= deadline:
                raise TimeoutError()
            connection.request("POST", target, data, {"Content-Type": "application/x-tar", "Connection": "close"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise SandboxError("The local engine refused the image build.", response.status)
                return _stream(response, log, deadline)
        finally:
            timer.cancel()
    finally:
        connection.close()


def build(client: Client, history: History, dockerfile: str, files: Mapping[str, str | bytes] | None, platform: str | None,
          timeout: float, on_log: Callable[[str], None] | None, network: str, fleet_name: str | None = None) -> BuildResult:
    if fleet_name is not None:
        from ._lifecycle import _resource
        if (not client.keyed or client.local_settings or network != "off"
                or _resource(fleet_name).startswith("vmpal-image-")):
            raise SandboxError("Use a Fleet client, a unique image name and network off for Fleet builds.")
    else:
        if os.name == "nt" or sys.platform == "win32" or not hasattr(socket, "AF_UNIX"):
            raise SandboxError("Local Dockerfile builds require macOS or Linux.")
        path = client.build_socket()
    if network not in ("off", "internet") or platform not in (None, "linux/arm64", "linux/amd64"):
        raise SandboxError("Use network off or internet and platform linux/arm64 or linux/amd64.")
    if (type(timeout) not in (float, int) or not 0 < timeout <= threading.TIMEOUT_MAX
            or not math.isfinite(timeout) or (on_log is not None and not callable(on_log))):
        raise SandboxError("Use a positive timeout in seconds and an optional log callback.")
    query = {"networkmode": "none" if network == "off" else "default"}
    if platform:
        query["platform"] = platform
    target = "/build?" + urlencode(query)
    data = _context(dockerfile, files)
    started = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    log = _BuildLog(client, on_log)
    image_id = ""
    try:
        if fleet_name is None:
            image_id = _build(path, target, data, log, started + timeout)
        else:
            query = {"name": fleet_name}
            if platform:
                query["platform"] = platform
            conn, response = client.open("POST", "/images/build", query,
                                         {"Content-Type": "application/x-tar", "Content-Length": str(len(data))},
                                         timeout, lambda sock: sock.send(data))
            try:
                reply = client.answer(response)
            finally:
                conn.close()
            if (not isinstance(reply, dict) or reply.get("status") != "ready"
                    or not isinstance(reply.get("id"), str) or not _FLEET_IMAGE_ID.fullmatch(reply["id"])
                    or not isinstance(reply.get("logs", ""), str) or len(reply.get("logs", "")) > _LOG_LIMIT):
                raise SandboxError("Invalid Fleet build response.")
            if reply.get("logs"):
                log.append(reply["logs"])
            image_id = reply["id"]
    except (OSError, http.client.HTTPException) as error:
        if isinstance(error, TimeoutError) or time.monotonic() >= started + timeout:
            raise SandboxError("The image build timed out.") from None
        if isinstance(error, (FileNotFoundError, ConnectionRefusedError)):
            raise VMPalNotRunning() from None
        raise SandboxError("The connection to the build engine failed.") from None
    finally:
        result = BuildResult(str(uuid.uuid4()), image_id, "ready" if image_id else "failed", log.contents(),
                             log.truncated, started_at, int((time.monotonic() - started) * 1000))
        history.record(result)
    return result
