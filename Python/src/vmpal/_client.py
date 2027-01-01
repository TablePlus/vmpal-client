from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import socket
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import CancelledError
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Generator, Literal, Optional

from ._errors import CapacityError, SandboxError, refusal

CHUNK = 1 << 18


class VMPalNotRunning(SandboxError):
    """Nothing answers on this computer: Containers is off, or VMPal isn't installed."""

    def __init__(self, message: str = "Sandboxes run in VMPal's container engine, which isn't running. "
                 "Turn Containers on: VMPal › Settings › Containers, or vmpal containers on."):
        super().__init__(message)


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _endpoint(url: str, key: str, *, local: bool = False, variable: str = "sandbox URL or API key") -> tuple[str, str]:
    invalid = "VMPal returned an invalid local sandbox endpoint." if local else f"Invalid {variable}."
    if not isinstance(url, str) or not isinstance(key, str) or not re.fullmatch(r"[!-~]+", key):
        raise SandboxError(invalid)
    try:
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.port == 0 or "?" in url or "#" in url or re.search(r"[\s\\\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})", url)):
            raise SandboxError(invalid)
        if local and (parts.scheme != "http" or parts.path != "/v1" or not ipaddress.ip_address(parts.hostname).is_loopback):
            raise SandboxError(invalid)
    except ValueError:
        raise SandboxError(invalid) from None
    return url.rstrip("/"), key


# Checked for configuration and migration errors, respectively.
_ENV_PAIRS = (("VMPAL_V1_API_URL", "VMPAL_API_KEY"), ("VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY"))


def _configured() -> Optional[tuple[str, str]]:
    """Keep credentials paired. Never fall back to another host on a configuration error."""
    current, retired = _ENV_PAIRS
    url, key = map(os.getenv, current)
    if not url and not key:
        if any(map(os.getenv, retired)):
            raise SandboxError("VMPAL_SANDBOX_URL and VMPAL_SANDBOX_KEY are no longer supported. "
                               "Set VMPAL_V1_API_URL and VMPAL_API_KEY or use VMPAL_SANDBOX_SOCKET.")
        return None
    if not url or not key or not key.strip():
        raise SandboxError("Set VMPAL_V1_API_URL and VMPAL_API_KEY together.")
    return _endpoint(url, key, variable="VMPAL_V1_API_URL or VMPAL_API_KEY")


def _ask_engine(path: str) -> tuple[str, str]:
    if not hasattr(socket, "AF_UNIX"):
        raise VMPalNotRunning("On Windows, set VMPAL_V1_API_URL and VMPAL_API_KEY from VMPal Settings › Sandboxes › Add Client.")
    connection = _UnixConnection(path, 30)
    try:
        connection.request("POST", "/_vmpal/sandbox-api")
        response = connection.getresponse()
        body = response.read()
    except (OSError, http.client.HTTPException) as error:
        raise VMPalNotRunning() from error
    finally:
        connection.close()
    if response.status == 404:
        raise SandboxError("This VMPal has no sandbox API yet: update VMPal, then try again.", 404)
    if response.status != 200:
        raise refusal(response.status, body, response.getheader("Retry-After"))
    answer = json.loads(body)
    if not isinstance(answer, dict) or answer.get("api") != 1:
        raise SandboxError("VMPal returned an invalid local sandbox endpoint.")
    return _endpoint(answer.get("url", ""), answer.get("key", ""), local=True)


class Transfer:
    """One payload stream. Exclude multipart framing, include archive metadata."""

    def __init__(self, on_progress: Callable[[int], None] | None, cancel: Callable[[], bool] | None):
        if on_progress is not None and not callable(on_progress):
            raise SandboxError("on_progress must be a callback taking a byte count.")
        if cancel is not None and not callable(cancel):
            raise SandboxError("cancel must be a predicate taking no arguments.")
        self.on_progress = on_progress
        self.cancel = cancel
        self.total = 0
        self.check()

    def check(self) -> None:
        if self.cancel is not None and self.cancel():
            raise CancelledError("File transfer cancelled.")

    def advance(self, size: int) -> None:
        self.total += size
        if self.on_progress is not None:
            self.on_progress(self.total)
        self.check()

    def finish(self) -> None:
        if self.total == 0:
            self.advance(0)
        else:
            self.check()


class Client:
    """One operation and all objects it returns keep this transport for their entire life."""

    __slots__ = ("_lock", "_socket", "_found", "_build_socket", "keyed")

    def __init__(self, socket_path: str, configured: Optional[tuple[str, str]] = None) -> None:
        self._lock = threading.Lock()
        self._socket = socket_path
        self._found = configured
        self.keyed = configured is not None
        self._build_socket = self._socket_path() if self.local_settings else socket_path

    @classmethod
    def bind(cls, url: str | None, api_key: str | None, socket: str | os.PathLike[str] | None) -> Client:
        """Bind exactly one source of credentials without changing process-wide settings."""
        if socket is not None:
            if url is not None or api_key is not None:
                raise SandboxError("Specify socket or both url and api_key.")
            path = os.fspath(socket) if isinstance(socket, os.PathLike) else socket
            if not isinstance(path, str) or not path.strip() or "\0" in path:
                raise SandboxError("Specify a valid socket path.")
            return cls(os.path.abspath(path))
        if url is None and api_key is None:
            return cls.current()
        if url is None or api_key is None:
            raise SandboxError("Specify url and api_key together.")
        return cls("", _endpoint(url, api_key))

    @classmethod
    def current(cls) -> Client:
        configured = _configured()
        if configured:
            return cls("", configured)
        return cls._local(cls._socket_path())

    @staticmethod
    def _socket_path() -> str:
        path = os.environ.get("VMPAL_SANDBOX_SOCKET") or str(Path.home() / ".vmpal" / "docker.sock")
        return os.path.abspath(path)

    def build_socket(self) -> str:
        """Image builds never go over a configured HTTP endpoint."""
        if self._build_socket:
            return self._build_socket
        raise SandboxError("Build images locally using native discovery or a loopback Settings client.")

    @classmethod
    @lru_cache(maxsize=8)
    def _local(cls, path: str) -> Client:
        # Only cache discovery by socket. Explicit URLs and keys never enter this cache.
        return cls(path)

    def _address(self, stale: Optional[tuple[str, str]] = None) -> tuple[str, str]:
        with self._lock:
            if self._found is None or (self._socket and self._found == stale):
                self._found = _ask_engine(self._socket)
            return self._found

    @property
    def local_settings(self) -> bool:
        """Project credentials may only be provisioned at a local Settings endpoint."""
        if not self.keyed or not self._found:
            return False
        parts = urllib.parse.urlsplit(self._found[0])
        try:
            return not parts.path and ipaddress.ip_address(parts.hostname or "").is_loopback
        except ValueError:
            return False

    def redacted(self, message: str) -> str:
        if self._found:
            url, key = self._found
            message = message.replace(url, "[endpoint]").replace(key, "[key]")
        return message

    def open(self, method: str, path: str, query: dict[str, Any], headers: dict[str, str], timeout: Optional[float],
             send: Optional[Callable[[http.client.HTTPConnection], None]] = None,
             opened: Optional[Callable[[http.client.HTTPConnection], None]] = None,
             ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """Sends a request and answers its connection and response. The engine's address and key are new each time it starts:
        a refused connection or key is asked for once more, before anything was sent."""
        address = self._address()
        for attempt in (1, 2):
            url, key = address
            parts = urllib.parse.urlsplit(url)
            kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            connection = kind(parts.hostname or "", parts.port, timeout=timeout)
            connection.set_debuglevel(0)  # Never trace the Authorization header.
            try:
                connection.connect()
            except OSError as error:
                connection.close()
                if attempt == 1 and (fresh := self._address(address)) != address:
                    address = fresh
                    continue
                raise VMPalNotRunning() from error
            if opened:
                opened(connection)
            try:
                target = parts.path.rstrip("/") + path
                if query:
                    target += "?" + urllib.parse.urlencode(query)
                connection.putrequest(method, target)
                connection.putheader("Authorization", f"Bearer {key}")
                connection.putheader("Connection", "close")
                for name, value in headers.items():
                    connection.putheader(name, value)
                connection.endheaders()
                early = None
                if send:
                    try:
                        send(connection)
                    except (BrokenPipeError, ConnectionResetError) as error:
                        early = error  # An error answered before the whole body
                try:
                    response = connection.getresponse()
                except (OSError, http.client.HTTPException) as error:
                    raise early or error
            except BaseException:
                connection.close()
                raise
            if self._socket and response.status == 401 and attempt == 1 and not send and (fresh := self._address(address)) != address:
                connection.close()
                address = fresh
                continue
            return connection, response
        raise AssertionError

    def validate_retry(self, capacity_retry: float, retry_cancel: threading.Event | None) -> None:
        if (type(capacity_retry) not in (float, int) or not math.isfinite(capacity_retry) or capacity_retry < 0
                or ((capacity_retry or retry_cancel is not None) and not self.keyed)):
            raise SandboxError("capacity_retry requires nonnegative seconds and a Settings or Fleet key.")
        if retry_cancel is not None and not isinstance(retry_cancel, threading.Event):
            raise SandboxError("retry_cancel must be a threading.Event.")

    def submit_create(self, path: str, body: dict[str, Any], deadline: float, capacity_retry: float,
                      retry_cancel: threading.Event | None) -> Any:
        """Resubmit a refused create within the retry window. Keep one idempotency key."""
        self.validate_retry(capacity_retry, retry_cancel)
        if capacity_retry:
            # Keep nested env, volume, label and policy fields fixed across attempts.
            body = json.loads(json.dumps(body))
        until = None
        delay = 1.0
        while True:
            try:
                return self.call("POST", path, body=body, timeout=max(0.001, min(60, deadline - time.monotonic())),
                                 again=until is None)
            except CapacityError as error:
                if not capacity_retry:
                    raise
                if until is None:
                    until = min(deadline, time.monotonic() + capacity_retry)
                wait = delay if error.retry_after is None else max(0.1, error.retry_after)
                if wait >= until - time.monotonic() or wait > threading.TIMEOUT_MAX:
                    raise
                if retry_cancel is None:
                    time.sleep(wait)
                elif retry_cancel.wait(wait):
                    raise
                if time.monotonic() >= until:
                    raise
                delay = min(8.0, delay * 2)

    def call(self, method: str, path: str, query: Optional[dict[str, Any]] = None, body: Any = None, wait: int = 0,
             timeout: Optional[float] = None, again: bool = False, raw: bool | Literal["video"] = False, *,
             if_match: Optional[str] = None, etags: Optional[list[str]] = None, with_status: bool = False,
             deadline: Optional[float] = None) -> Any:
        """A JSON request. again: a connection that drops is tried once more (only for what's safe to ask twice)."""
        query = dict(query or {})
        if wait:
            query["wait"] = wait
        # Conditional updates include an explicit JSON null when resetting policy.
        data = json.dumps(body).encode() if body is not None or if_match is not None else None
        headers = {"Content-Type": "application/json", "Content-Length": str(len(data))} if data is not None else {}
        if if_match is not None:
            headers["If-Match"] = if_match
        if data is None and method in ("POST", "PUT"):
            headers["Content-Length"] = "0"

        def send(connection: http.client.HTTPConnection) -> None:
            connection.send(data)

        for attempt in (1, 2):
            try:
                budget = wait + 60 if timeout is None else timeout
                if deadline is not None:
                    # A dropped long poll must not give its retry a fresh timeout.
                    budget = min(budget, deadline - time.monotonic())
                    if budget <= 0:
                        raise SandboxError("Timed out waiting for VMPal.")
                connection, response = self.open(method, path, query, headers, budget,
                                                 send if data is not None else None)
                try:
                    if etags is not None:
                        etags.extend(response.headers.get_all("ETag", []))
                    answer = self.answer(response, raw=raw)
                    return (response.status, answer) if with_status else answer
                finally:
                    connection.close()
            except (OSError, http.client.HTTPException) as error:
                if again and attempt == 1:
                    continue
                raise SandboxError(f"The connection to VMPal dropped: {type(error).__name__}") from None

    def answer(self, response: http.client.HTTPResponse, *, raw: bool | Literal["video"] = False) -> Any:
        if response.status >= 300:
            data = response.read((1 << 20) + 1)
            if len(data) > (1 << 20) or response.length:
                data = b""
            raise refusal(response.status, data, response.getheader("Retry-After"), self.redacted)
        if raw:
            limit = (32 if raw == "video" else 64) << 20
            message = "Recording exceeds 32 MiB." if raw == "video" else "Screenshot exceeds 64 MiB."
            if response.length is not None and response.length > limit:
                raise SandboxError(message)
            body = response.read(limit + 1)
            if len(body) > limit:
                raise SandboxError(message)
            if response.length:
                raise SandboxError("Incomplete recording response." if raw == "video" else "Incomplete screenshot response.")
        else:
            body = response.read()
        if raw == "video" and response.headers.get_content_type() != "video/mp4":
            raise SandboxError("Expected an MP4 recording.")
        if raw:
            return body
        return json.loads(body) if body.strip() else {}

    def upload(self, path: str, query: dict[str, Any], write: Callable[[Callable[[bytes], None]], None],
               *, multipart: bool = False, transfer: Transfer | None = None) -> Any:
        """Stream raw data to the native API or a single multipart file to the toolbox."""
        headers = {"Transfer-Encoding": "chunked"}
        if multipart:
            boundary = uuid.uuid4().hex
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"

        def send(connection: http.client.HTTPConnection) -> None:
            def chunk(data: bytes) -> None:
                if data:
                    connection.send(b"%x\r\n%b\r\n" % (len(data), data))

            def payload(data: bytes) -> None:
                if transfer:
                    transfer.check()
                chunk(data)
                if transfer:
                    transfer.advance(len(data))

            if multipart:
                chunk((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="upload"\r\n'
                       'Content-Type: application/octet-stream\r\n\r\n').encode())
            write(payload)
            if transfer:
                transfer.finish()
            if multipart:
                chunk(f"\r\n--{boundary}--\r\n".encode())
            connection.send(b"0\r\n\r\n")

        try:
            connection, response = self.open("POST" if multipart else "PUT", path, query, headers, 600, send)
            try:
                return self.answer(response)
            finally:
                connection.close()
        except (OSError, http.client.HTTPException) as error:
            raise SandboxError(f"The connection to VMPal dropped: {type(error).__name__}") from None

    def download(self, path: str, query: dict[str, Any], *, transfer: Transfer | None = None) -> Generator[bytes, None, None]:
        if transfer:
            transfer.check()
        try:
            connection, response = self.open("GET", path, query, {}, 600)
            try:
                if response.status >= 300:
                    self.answer(response)
                length = response.length
                # read1 delivers partial chunks immediately, even if a peer is
                # waiting for the caller before producing the next chunk.
                watch = transfer and (transfer.cancel is not None or transfer.on_progress is not None)
                read = response.read1 if watch else response.read
                while data := read(CHUNK):
                    if length is not None:
                        length -= len(data)
                    if transfer:
                        transfer.advance(len(data))
                    yield data
                    if transfer:
                        transfer.check()
                if length:  # A sized read(n) answers short instead of raising
                    raise http.client.IncompleteRead(b"", length)
                if transfer:
                    transfer.finish()
            finally:
                response.close()
                connection.close()
        except (OSError, http.client.HTTPException) as error:
            raise SandboxError(f"The connection to VMPal dropped: {type(error).__name__}") from None
