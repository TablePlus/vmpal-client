"""Typed Linux toolbox operations for keyed local and Fleet sandboxes."""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import unquote, urlencode

from ._client import CHUNK, Client, SandboxError
from ._errors import refusal
from ._fleet import absolute

_LIMIT = 16 << 20
_MAX_FILES = 128
_MAX_EVENT = 65536


@dataclass(frozen=True)
class FileInfo:
    name: str
    path: str
    size: int
    is_dir: bool
    mode: str
    permissions: str
    owner: str
    group: str
    mod_time: str
    modified_at: str


@dataclass(frozen=True)
class FileReplaceResult:
    file: str
    success: bool
    error: str | None


@dataclass(frozen=True)
class SignedFileLink:
    """Keep this URL private. Anyone holding it can use it until expiry."""

    url: str = field(repr=False)
    method: str
    path: str
    expires_at: str


@dataclass(frozen=True)
class FileMatch:
    file: str
    line: int
    content: str


@dataclass(frozen=True)
class GrepResult:
    items: list[FileMatch]
    skipped: list[str]


@dataclass(frozen=True)
class GlobResult:
    files: list[str]
    skipped: list[str]


@dataclass(frozen=True)
class BulkReadResult:
    """Results and individual failures by absolute sandbox path."""

    files: dict[str, bytes]
    errors: dict[str, str]


@dataclass(frozen=True)
class WrittenFile:
    path: str
    bytes: int


@dataclass(frozen=True)
class BulkWriteResult:
    """Writes are atomic per file. Check errors for partial failures."""

    files: list[WrittenFile]
    errors: list[str]


@dataclass(frozen=True)
class FileEvent:
    """Paths are relative to the watched directory. Timestamps are Unix milliseconds."""

    type: str
    name: str = ""
    is_dir: bool = False
    timestamp: int = 0
    dropped: bool = False


def _text(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or len(value) > 4096:
        raise SandboxError("Expected a nonempty string of at most 4096 bytes.")
    try:
        if len(value.encode()) > 4096:
            raise SandboxError("Expected at most 4096 bytes.")
    except UnicodeError:
        raise SandboxError("Expected valid UTF-8.") from None
    return value


def _path(name: str) -> str:
    # POSIX normpath preserves exactly two leading slashes. Linux treats them as root.
    return _text("/" + absolute(_text(name)).lstrip("/"))


def _paths(paths: Sequence[str]) -> list[str]:
    if isinstance(paths, (str, bytes)) or not 1 <= len(paths) <= _MAX_FILES:
        raise SandboxError("Specify 1 to 128 files per batch.")
    names = [_path(name) for name in paths]
    if len(set(names)) != len(names):
        raise SandboxError("Duplicate path in file batch.")
    return names


def _metadata(value: dict[str, Any]) -> FileInfo:
    try:
        return FileInfo(value["name"], value["path"], value["size"], value["isDir"], value["mode"],
                        value["permissions"], value["owner"], value["group"], value["modTime"], value["modifiedAt"])
    except (TypeError, KeyError):
        raise SandboxError("Invalid file metadata.") from None


def _read(response: http.client.HTTPResponse, limit: int) -> bytes:
    if response.length is not None and response.length > limit:
        raise SandboxError("Sandbox response exceeds the size limit.")
    body = response.read(limit + 1)
    if len(body) > limit:
        raise SandboxError("Sandbox response exceeds the size limit.")
    if response.length:
        raise SandboxError("Incomplete sandbox response.")
    return body


def _parse(body: bytes) -> Any:
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise SandboxError("Invalid response from the sandbox.") from None


def _check_status(client: Client, response: http.client.HTTPResponse) -> None:
    if not 200 <= response.status < 300:
        raise refusal(response.status, _read(response, 1 << 20), response.getheader("Retry-After"), client.redacted)


class _FileAPI:
    _client: Client
    _toolbox: str | None

    def _target(self, route: str) -> str:
        if not self._client.keyed or not self._toolbox or not re.fullmatch(r"/toolbox/(?!vm_)[\w-]+", self._toolbox):
            raise SandboxError("Advanced file and Git operations require a Linux image sandbox with a Settings or Fleet client key.")
        return self._toolbox + route

    def _request(self, method: str, route: str, query: dict[str, Any] | None = None, *,
                 parts: Sequence[bytes] = (), content_type: str = "application/json",
                 limit: int = _LIMIT) -> tuple[bytes, str]:
        headers = {}
        if parts:
            headers["Content-Type"] = content_type
        if parts or method in ("PUT", "POST"):
            headers["Content-Length"] = str(sum(map(len, parts)))

        def send(conn: http.client.HTTPConnection) -> None:
            for part in parts:
                for offset in range(0, len(part), CHUNK):
                    conn.send(part[offset:offset + CHUNK])

        try:
            connection, response = self._client.open(method, self._target(route), query or {}, headers,
                                                     600 if route in ("/git/clone", "/git/push", "/git/pull") else 85, send if parts else None)
            try:
                with response:
                    _check_status(self._client, response)
                    return _read(response, limit), response.getheader("Content-Type", "")
            finally:
                connection.close()
        except (OSError, http.client.HTTPException) as error:
            raise SandboxError(f"The connection to VMPal dropped: {type(error).__name__}") from None

    def _json(self, method: str, route: str, query: dict[str, Any] | None = None, body: Any = None) -> Any:
        parts = () if body is None else (json.dumps(body).encode(),)
        data, _ = self._request(method, route, query, parts=parts)
        return _parse(data) if data else None


class ExtendedFiles(_FileAPI):
    """Additional methods of Sandbox.files for Linux images using a client key."""

    def list(self, path: str, *, depth: int = 1) -> list[FileInfo]:
        """List entries up to depth levels below path. Depth 1 lists immediate children."""
        if type(depth) is not int or not 1 <= depth <= 256:
            raise SandboxError("Depth must be between 1 and 256.")
        values = self._json("GET", "/files", {"path": _path(path), "depth": depth})
        if not isinstance(values, list):
            raise SandboxError("Invalid directory listing.")
        return [_metadata(value) for value in values]

    def stat(self, path: str) -> FileInfo:
        return _metadata(self._json("GET", "/files/info", {"path": _path(path)}))

    def chmod(self, path: str, *, mode: str | None = None, owner: str | None = None, group: str | None = None) -> None:
        """Set octal permissions such as "755", the owner, the group, or any combination."""
        if mode is None and owner is None and group is None:
            raise SandboxError("Specify at least one of mode, owner or group.")
        query = {"path": _path(path)}
        if mode is not None:
            if not re.fullmatch(r"[0-7]{1,4}", _text(mode)):
                raise SandboxError("Provide an octal mode such as 755.")
            query["mode"] = mode
        if owner is not None:
            query["owner"] = _text(owner)
        if group is not None:
            query["group"] = _text(group)
        self._json("POST", "/files/permissions", query)

    def replace(self, files: Sequence[str], pattern: str, value: str) -> list[FileReplaceResult]:
        """Replace literal text in each file. Check each result for partial failures."""
        names = _paths(files)
        if not isinstance(pattern, str) or not pattern or not isinstance(value, str):
            raise SandboxError("Provide a nonempty search string and a replacement string.")
        raw = self._json("POST", "/files/replace", body={"files": names, "pattern": pattern, "newValue": value})
        if not isinstance(raw, list) or len(raw) != len(names):
            raise SandboxError("Incomplete file replacement response.")
        result = []
        for name, item in zip(names, raw):
            if (not isinstance(item, dict) or item.get("file") != name or type(item.get("success")) is not bool
                    or not isinstance(item.get("error"), (str, type(None)))):
                raise SandboxError("Invalid file replacement response.")
            result.append(FileReplaceResult(name, item["success"], item.get("error")))
        return result

    def _signed_file(self, path: str, method: str, seconds: int) -> SignedFileLink:
        toolbox = self._target("")
        if type(seconds) is not int or not 1 <= seconds <= 604800:
            raise SandboxError("File link lifetime must be 1 to 604800 whole seconds.")
        path = _path(path)
        expires = int(time()) + seconds
        stamp = datetime.fromtimestamp(expires, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {"method": method, "path": path, "expires_at": stamp}
        route = "/sandboxes/" + toolbox.split("/")[-1] + "/files/sign"
        raw = self._client.call("POST", route, body=body)
        signature = raw.get("signature") if isinstance(raw, dict) else None
        if (not isinstance(signature, str) or not re.fullmatch(r"[\w-]+", signature, re.ASCII)
                or any(raw.get(key) != value for key, value in body.items()) or not self._client._found):
            raise SandboxError("Invalid signed file link.")
        # Keep the endpoint pinned, even if the server returned an internal address.
        query = urlencode({"path": path, "expires": expires, "signature": signature})
        operation = "download" if method == "GET" else "upload"
        url = f"{self._client._found[0]}{toolbox}/files/{operation}?{query}"
        return SignedFileLink(url, method, path, stamp)

    def presigned_download_url(self, path: str, *, expires_in_seconds: int = 60) -> SignedFileLink:
        """Create a temporary GET link. The URL grants access without the client key."""
        return self._signed_file(path, "GET", expires_in_seconds)

    def presigned_upload_url(self, path: str, *, expires_in_seconds: int = 60) -> SignedFileLink:
        """Create a temporary POST link. Send multipart/form-data with a part named file."""
        return self._signed_file(path, "POST", expires_in_seconds)

    def mkdir(self, path: str) -> None:
        """Create a directory and any missing parents."""
        self._json("POST", "/files/folder", {"path": _path(path)})

    def move(self, source: str, destination: str) -> None:
        """Move to a new path. An existing destination is a conflict."""
        source, destination = _path(source), _path(destination)
        if "/" in (source, destination):
            raise SandboxError("Cannot move the sandbox root.")
        self._json("POST", "/files/move", {"source": source, "destination": destination})

    def remove(self, path: str, *, recursive: bool = False) -> None:
        """Delete a file, or a directory when recursive=True."""
        target = _path(path)
        if target == "/":
            raise SandboxError("Cannot remove the sandbox root.")
        if not isinstance(recursive, bool):
            raise SandboxError("recursive must be a boolean.")
        self._json("DELETE", "/files", {"path": target, "recursive": str(recursive).lower()})

    def grep(self, path: str, pattern: str) -> GrepResult:
        """Search recursively for literal text. Line numbers start at 1."""
        raw = self._json("GET", "/files/find", {"path": _path(path), "pattern": _text(pattern)})
        try:
            return GrepResult([FileMatch(item["file"], item["line"], item["content"]) for item in raw["items"]], raw["skipped"])
        except (TypeError, KeyError):
            raise SandboxError("Invalid file search result.") from None

    def glob(self, path: str, pattern: str) -> GlobResult:
        """Search recursively for matching base names, for example '*.py'."""
        raw = self._json("GET", "/files/search", {"path": _path(path), "pattern": _text(pattern)})
        try:
            return GlobResult(raw["files"], raw["skipped"])
        except (TypeError, KeyError):
            raise SandboxError("Invalid file search result.") from None

    def read_many(self, paths: Sequence[str]) -> BulkReadResult:
        """Read up to 128 files (16 MiB total). Check result.errors for missing files."""
        names = _paths(paths)
        data, content_type = self._request("POST", "/files/bulk-download",
                                           parts=(json.dumps({"paths": names}).encode(),), limit=_LIMIT + (3 << 20))
        return _parse_batch(names, content_type, data)

    def write_many(self, files: Mapping[str, str | bytes]) -> BulkWriteResult:
        """Write up to 128 files (16 MiB total). The toolbox replaces each file atomically."""
        if not isinstance(files, Mapping) or len(files) > _MAX_FILES:
            raise SandboxError("Expected a mapping with 1 to 128 files.")
        keys = list(files)
        names = _paths(keys)
        sizes: dict[str, int] = {}
        boundary = uuid.uuid4().hex
        remaining = _LIMIT
        parts = []
        for index, (key, name) in enumerate(zip(keys, names)):
            content = files[key]
            if not isinstance(content, (str, bytes)):
                raise SandboxError("Expected a string or bytes per file.")
            if len(content) > remaining:
                raise SandboxError("Batch upload exceeds 16 MiB.")
            data = content.encode() if isinstance(content, str) else content
            remaining -= len(data)
            if remaining < 0:
                raise SandboxError("Batch upload exceeds 16 MiB.")
            sizes[name] = len(data)
            field = f'--{boundary}\r\nContent-Disposition: form-data; name="files[{index}].'
            header = (f'{field}path"\r\n\r\n{name}\r\n{field}file"; filename="upload"\r\n'
                      'Content-Type: application/octet-stream\r\n\r\n')
            parts.extend([header.encode(), data, b"\r\n"])
        parts.append(f"--{boundary}--\r\n".encode())
        raw, _ = self._request("POST", "/files/bulk-upload", {"atomic": "true"}, parts=parts,
                               content_type=f"multipart/form-data; boundary={boundary}")
        result = _parse(raw)
        try:
            written = [WrittenFile(item["path"], item["bytes"]) for item in result["files"]]
            errors = result["errors"]
            if not isinstance(errors, list) or not all(isinstance(error, str) for error in errors):
                raise SandboxError("Invalid batch upload errors.")
            for entry in written:
                if sizes.pop(entry.path) != entry.bytes:
                    raise SandboxError("Unexpected byte count in batch upload.")
            if sizes and not errors:
                raise SandboxError("Incomplete batch upload.")
            return BulkWriteResult(written, [self._client.redacted(error) for error in errors])
        except (TypeError, KeyError):
            raise SandboxError("Invalid batch upload result.") from None

    def watch_dir(self, path: str, on_event: Callable[[FileEvent], None], *, recursive: bool = False) -> FileWatch:
        """Subscribe to changes in a directory. Close with stop() or a with block."""
        if not callable(on_event) or not isinstance(recursive, bool):
            raise SandboxError("Expected a watch callback and a boolean recursive argument.")
        query = {"path": _path(path), "recursive": str(recursive).lower()}
        return FileWatch(self._client, self._target("/files/watch"), query, on_event)


# Toolbox returns the full path in filename and, when necessary, filename*.
# Some MIME readers prefer the lossy ASCII fallback or discard directories.
_PART = re.compile(
    rb'^Content-Disposition:[ \t]*form-data;[ \t]*name="(file|error)";[ \t]*filename="([^"\r\n]*)"'
    rb"(?:;[ \t]*filename\*=UTF-8''([^\s;]+))?\r?$", re.I | re.M,
)


def _parse_batch(names: list[str], content_type: str, data: bytes) -> BulkReadResult:
    match = re.fullmatch(r'multipart/form-data;\s*boundary=(?:"([!-~]{1,70})"|([!-~]{1,70}))', content_type, re.I)
    if not match:
        raise SandboxError("Invalid batch Content-Type.")
    marker = b"--" + (match.group(1) or match.group(2)).encode()
    boundary = re.compile(b"\r\n" + re.escape(marker) + b"(?=\r\n|--)")
    files: dict[str, bytes] = {}
    errors: dict[str, str] = {}
    remaining = _LIMIT
    offset = 0
    while True:
        if not data.startswith(marker, offset):
            raise SandboxError("Invalid batch boundary.")
        offset += len(marker)
        if data.startswith(b"--", offset):
            if len(data) > offset + 4 or data[offset + 2:] not in (b"", b"\r\n"):
                raise SandboxError("Invalid batch ending.")
            break
        end = data.find(b"\r\n\r\n", offset, offset + 32768)
        if end < 0 or not data.startswith(b"\r\n", offset):
            raise SandboxError("Invalid batch headers.")
        part = _PART.search(data, offset + 2, end)
        if not part:
            raise SandboxError("Missing batch path.")
        try:
            name = unquote(part[3].decode("ascii"), errors="strict") if part[3] else part[2].decode()
        except UnicodeError:
            raise SandboxError("Invalid UTF-8 in batch path.") from None
        is_file = part[1] == b"file"
        if name not in names or name in errors or (is_file and name in files):
            raise SandboxError("Duplicate or unexpected path in batch response.")
        start = end + 4
        next_part = boundary.search(data, start)
        if not next_part:
            raise SandboxError("Incomplete file transfer.")
        stop = next_part.start()
        if is_file:
            remaining -= stop - start
            if remaining < 0:
                raise SandboxError("Batch download exceeds 16 MiB.")
            files[name] = data[start:stop]
        else:
            if stop - start > 65536:
                raise SandboxError("Batch error too large.")
            error = _parse(data[start:stop])
            if not isinstance(error, dict) or error.get("path") != name or not isinstance(error.get("message"), str):
                raise SandboxError("Invalid file error in batch download.")
            # A source read may have failed after streaming some of the file.
            files.pop(name, None)
            errors[name] = error["message"]
        offset = stop + 2
    if len(files) + len(errors) != len(names):
        raise SandboxError("Incomplete batch download.")
    return BulkReadResult(files, errors)


def _file_event(data: bytes) -> FileEvent:
    value = _parse(data)
    if (not isinstance(value, dict) or value.get("type") not in ("create", "write", "chmod", "rename", "remove")
            or not isinstance(value.get("name"), str) or not value["name"]
            or type(value.get("timestamp")) is not int or not isinstance(value.get("isDir"), bool)):
        raise SandboxError("Invalid file event.")
    return FileEvent(value["type"], value["name"], value["isDir"], value["timestamp"])


class FileWatch:
    """Delivers ordered events on a background thread. Refresh the listing on overflow."""

    def __init__(self, client: Client, route: str, query: dict[str, str], on_event: Callable[[FileEvent], None]):
        self._stopping = threading.Event()
        self._error: BaseException | None = None
        self._socket: socket.socket | None = None
        self._on_event = on_event

        def remember(connection: http.client.HTTPConnection) -> None:
            # An HTTP/1.1 Connection: close response retains the live socket
            # even after getresponse() has detached it from HTTPConnection.
            self._socket = connection.sock

        try:
            self._connection, self._response = client.open("GET", route, query, {"Accept": "text/event-stream"},
                                                            85, opened=remember)
            try:
                _check_status(client, self._response)
                if self._response.headers.get_content_type() != "text/event-stream":
                    raise SandboxError("Expected a file event stream.")
                self._thread = threading.Thread(target=self._run, name="VMPal file watch", daemon=True)
                self._thread.start()
            except BaseException:
                self._response.close()
                self._connection.close()
                raise
        except (OSError, http.client.HTTPException) as error:
            raise SandboxError(f"Could not open the file watch: {type(error).__name__}") from None

    def _run(self) -> None:
        try:
            self._events()
        except (OSError, http.client.HTTPException) as error:
            if not self._stopping.is_set():
                self._error = SandboxError(f"The file watch disconnected: {type(error).__name__}")
        except BaseException as error:
            self._error = error
        finally:
            self._response.close()
            self._connection.close()

    def _events(self) -> None:
        kind = b""
        data = bytearray()
        while not self._stopping.is_set():
            line = self._response.readline(_MAX_EVENT + 1)
            if self._stopping.is_set():
                return
            if not line:
                raise SandboxError("The file watch disconnected.")
            if len(line) > _MAX_EVENT:
                raise SandboxError("File event too large.")
            line = line.rstrip(b"\r\n")
            if line:
                field, _, value = line.partition(b":")
                if field == b"event":
                    kind = value.strip()
                elif field == b"data":
                    if len(data) + len(value) >= _MAX_EVENT:
                        raise SandboxError("File event too large.")
                    data.extend(value + b"\n")
                continue
            if kind == b"fs":
                event = _file_event(bytes(data))
                self._on_event(event)
                if event.type == "remove" and event.name == ".":
                    return
            elif kind == b"overflow":
                self._on_event(FileEvent("overflow", dropped=True))
            elif kind == b"error":
                raise SandboxError("File watch failed.")
            kind = b""
            data.clear()

    def stop(self) -> None:
        """Request shutdown. This may also be called from the callback."""
        self._stopping.set()
        # Wake the reader without closing its buffer or waiting on its lock.
        if self._socket is not None:
            try:
                socket.socket.shutdown(self._socket, socket.SHUT_RDWR)
            except OSError:
                pass

    def wait_for_exit(self, timeout: float | None = None) -> None:
        """Join the watcher, propagating callback and stream errors."""
        if threading.current_thread() is self._thread:
            raise RuntimeError("Cannot wait for the watcher in its own callback.")
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise TimeoutError("The file watch is still running.")
        if self._error is not None:
            raise self._error

    def __enter__(self) -> FileWatch:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.stop()
        if exc_type is None:
            self.wait_for_exit()
        else:
            self._thread.join()
