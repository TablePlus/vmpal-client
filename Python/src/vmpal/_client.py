from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import urllib.parse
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


def _ask_engine() -> tuple[str, str]:
    path = os.environ.get("VMPAL_SANDBOX_SOCKET") or str(Path.home() / ".vmpal" / "docker.sock")
    if not hasattr(socket, "AF_UNIX"):
        raise VMPalNotRunning("For Windows hosts, use a Daytona SDK with a VMPal sandbox client key.")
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
    return answer["url"], answer["key"]


def _message(status: int, body: bytes) -> str:
    try:
        return json.loads(body)["message"]
    except (ValueError, KeyError, TypeError):
        return f"VMPal answered {status}."


class Client:
    """The sandbox API (docs/api.md): VMPAL_SANDBOX_URL and VMPAL_SANDBOX_KEY, else this computer's VMPal."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._found: Optional[tuple[str, str]] = None

    def _address(self, stale: Optional[tuple[str, str]] = None) -> tuple[str, str]:
        url, key = os.environ.get("VMPAL_SANDBOX_URL"), os.environ.get("VMPAL_SANDBOX_KEY")
        if url:
            if not key:
                raise SandboxError("VMPAL_SANDBOX_URL is set without VMPAL_SANDBOX_KEY.")
            return url, key
        with self._lock:
            if self._found is None or self._found == stale:
                self._found = _ask_engine()
            return self._found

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
            if response.status == 401 and attempt == 1 and not send and (fresh := self._address(address)) != address:
                connection.close()
                address = fresh
                continue
            return connection, response
        raise AssertionError

    def call(self, method: str, path: str, query: Optional[dict[str, Any]] = None, body: Any = None, wait: int = 0,
             timeout: Optional[float] = None, again: bool = False) -> Any:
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
                    return self.answer(response)
                finally:
                    connection.close()
            except (OSError, http.client.HTTPException) as error:
                if again and attempt == 1:
                    continue
                raise SandboxError(f"The connection to VMPal dropped: {error or type(error).__name__}") from error

    @staticmethod
    def answer(response: http.client.HTTPResponse) -> Any:
        body = response.read()
        if response.status >= 300:
            raise SandboxError(_message(response.status, body), response.status)
        return json.loads(body) if body.strip() else {}

    def upload(self, path: str, query: dict[str, Any], write: Callable[[Callable[[bytes], None]], None]) -> Any:
        """PUTs what write gives to its argument, as it comes."""
        def send(connection: http.client.HTTPConnection) -> None:
            write(lambda data: connection.send(b"%x\r\n%b\r\n" % (len(data), data)) if data else None)
            connection.send(b"0\r\n\r\n")

        try:
            connection, response = self.open("PUT", path, query, {"Transfer-Encoding": "chunked"}, 600, send)
            try:
                return self.answer(response)
            finally:
                connection.close()
        except (OSError, http.client.HTTPException) as error:
            raise SandboxError(f"The connection to VMPal dropped: {error or type(error).__name__}") from error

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
            raise SandboxError(f"The connection to VMPal dropped: {error or type(error).__name__}") from error
