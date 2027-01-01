from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import threading
import urllib.parse
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

CHUNK = 1 << 18


class SandboxError(Exception):
    """VMPal refused or couldn't do it. status is its HTTP status, 0 when there was no answer."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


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


def _endpoint(url: str, key: str, *, local: bool = False, variable: str = "VMPAL_SANDBOX_URL") -> tuple[str, str]:
    invalid = "VMPal returned an invalid local sandbox endpoint." if local else f"Invalid {variable}."
    if not isinstance(url, str) or not isinstance(key, str) or not re.fullmatch(r"[!-~]+", key):
        raise SandboxError(invalid)
    try:
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.port == 0 or parts.query or parts.fragment or re.search(r"[\s\\\x00-\x1f\x7f]|%(?![0-9a-fA-F]{2})", url)):
            raise SandboxError(invalid)
        if local and (parts.scheme != "http" or parts.path != "/v1" or not ipaddress.ip_address(parts.hostname).is_loopback):
            raise SandboxError(invalid)
    except ValueError:
        raise SandboxError(invalid) from None
    return url.rstrip("/"), key


# Only the legacy VMPAL_SANDBOX_URL pair distinguishes the engine API by path.
# The client address from Settings has no path. Fleet includes its routing prefix.
_ENV_PAIRS = (
    ("VMPAL_V1_API_URL", "VMPAL_API_KEY"),
    ("VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY"),
    ("DAYTONA_V2_API_URL", "DAYTONA_API_KEY"),
)


def _configured() -> Optional[tuple[str, str, bool]]:
    """Keep credentials paired. Never fall back to another host on a configuration error."""
    pairs = [(u, k) for u, k in _ENV_PAIRS if os.getenv(u) or os.getenv(k)]
    if not pairs:
        return None
    if len(pairs) > 1:
        raise SandboxError("Use only one URL and key pair. Found settings for " + ", ".join(u for u, _ in pairs) + ".")
    url_name, key_name = pairs[0]
    url, key = os.getenv(url_name), os.getenv(key_name)
    if not url or not key or not key.strip():
        raise SandboxError(f"Set {url_name} and {key_name} together.")
    url, key = _endpoint(url, key, variable=url_name)
    return url, key, url_name != "VMPAL_SANDBOX_URL" or url.endswith("/v1/sandbox")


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
        raise SandboxError(_message(response.status, body), response.status)
    answer = json.loads(body)
    if not isinstance(answer, dict) or answer.get("api") != 1:
        raise SandboxError("VMPal returned an invalid local sandbox endpoint.")
    return _endpoint(answer.get("url", ""), answer.get("key", ""), local=True)


def _message(status: int, body: bytes) -> str:
    try:
        return json.loads(body)["message"]
    except (ValueError, KeyError, TypeError):
        return f"VMPal answered {status}."


class Client:
    """One operation and all objects it returns keep this transport for their entire life."""

    __slots__ = ("_lock", "_socket", "_found", "keyed")

    def __init__(self, socket_path: str, configured: Optional[tuple[str, str, bool]] = None) -> None:
        self._lock = threading.Lock()
        self._socket = socket_path
        self._found: Optional[tuple[str, str]] = configured[:2] if configured else None
        self.keyed = bool(configured and configured[2])

    @classmethod
    def current(cls) -> Client:
        configured = _configured()
        if configured:
            return cls("", configured)
        path = os.environ.get("VMPAL_SANDBOX_SOCKET") or str(Path.home() / ".vmpal" / "docker.sock")
        return cls._local(os.path.abspath(path))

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

    def call(self, method: str, path: str, query: Optional[dict[str, Any]] = None, body: Any = None, wait: int = 0,
             timeout: Optional[float] = None, again: bool = False, raw: bool = False) -> Any:
        """A JSON request. again: a connection that drops is tried once more (only for what's safe to ask twice)."""
        query = dict(query or {})
        if wait:
            query["wait"] = wait
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", "Content-Length": str(len(data))} if data is not None else {}
        if data is None and method in ("POST", "PUT"):
            headers["Content-Length"] = "0"

        def send(connection: http.client.HTTPConnection) -> None:
            connection.send(data)

        for attempt in (1, 2):
            try:
                connection, response = self.open(method, path, query, headers, wait + 60 if timeout is None else timeout,
                                                 send if data is not None else None)
                try:
                    return self.answer(response, raw=raw)
                finally:
                    connection.close()
            except (OSError, http.client.HTTPException) as error:
                if again and attempt == 1:
                    continue
                raise SandboxError(f"The connection to VMPal dropped: {type(error).__name__}") from None

    def answer(self, response: http.client.HTTPResponse, *, raw: bool = False) -> Any:
        body = response.read()
        if response.status >= 300:
            raise SandboxError(self.redacted(str(_message(response.status, body))), response.status)
        if raw:
            return body
        return json.loads(body) if body.strip() else {}

    def upload(self, path: str, query: dict[str, Any], write: Callable[[Callable[[bytes], None]], None],
               *, multipart: bool = False) -> Any:
        """Stream raw data to the native API or a single multipart file to the toolbox."""
        headers = {"Transfer-Encoding": "chunked"}
        if multipart:
            boundary = uuid.uuid4().hex
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"

        def send(connection: http.client.HTTPConnection) -> None:
            def chunk(data: bytes) -> None:
                if data:
                    connection.send(b"%x\r\n%b\r\n" % (len(data), data))

            if multipart:
                chunk((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="upload"\r\n'
                       'Content-Type: application/octet-stream\r\n\r\n').encode())
            write(chunk)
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

    def download(self, path: str, query: dict[str, Any]) -> Iterator[bytes]:
        try:
            connection, response = self.open("GET", path, query, {}, 600)
            try:
                if response.status >= 300:
                    self.answer(response)
                length = response.length
                while data := response.read(CHUNK):
                    if length is not None:
                        length -= len(data)
                    yield data
                if length:  # A sized read(n) answers short instead of raising
                    raise http.client.IncompleteRead(b"", length)
            finally:
                connection.close()
        except (OSError, http.client.HTTPException) as error:
            raise SandboxError(f"The connection to VMPal dropped: {type(error).__name__}") from None
