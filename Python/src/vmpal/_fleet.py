"""VMPal's Settings and Fleet sandbox and toolbox APIs."""

from __future__ import annotations

import math
import posixpath
import re
import threading
import time
import uuid
from contextlib import closing, contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import quote

from . import _archive
from ._client import CHUNK, Client, SandboxError, Transfer


def segment(identifier: str) -> str:
    if not isinstance(identifier, str) or not identifier or identifier in (".", "..") or "/" in identifier:
        raise SandboxError("Invalid sandbox or process ID.")
    return quote(identifier, safe="")


def info(raw: dict[str, Any]) -> dict[str, Any]:
    if raw.get("class") == "vm" and "state" in raw:
        return raw
    status = raw["status"]
    if status in ("pending", "queued", "assigned", "booting"):
        state = "creating"
    elif status in ("paused", "pausing", "stopped", "stopping"):
        state = status
    elif status in ("deleted", "deleting"):
        state = "deleted"
    else:
        state = "ready" if status == "running" else "failed"
    image = raw.get("image") or {}
    if isinstance(image, dict):
        image = image.get("name") or image.get("id") or ""
    lifecycle = raw.get("lifecycle_policy") or {}
    value = {"id": raw["id"], "name": raw.get("name"), "state": state, "status": status, "error": raw.get("error"),
             "class": raw.get("class"), "created": raw.get("created_at"), "created_at": raw.get("created_at"),
             "image": raw.get("image_ref") or image, "network": "unknown",
             "persistent": raw.get("persistent"), "labels": raw.get("labels"), "user": raw.get("user"),
             "wake_on_request": lifecycle.get("wake_on_request"), "on_timeout": lifecycle.get("on_timeout"),
             "on_idle_timeout": lifecycle.get("on_idle_timeout"),
             "memoryMB": raw.get("memory_mib"), "idleSeconds": lifecycle.get("idle_expiry_seconds"),
             "lifetimeSeconds": lifecycle.get("timeout_seconds")}
    if state == "failed" and not value["error"]:
        value["error"] = f"The sandbox is {status}."
    if raw.get("cpu") is not None:
        value["cpus"] = int(raw["cpu"] * 2)
    if raw.get("disk_mib") is not None:
        value["diskGB"] = raw["disk_mib"] / 1024
    return {k: v for k, v in value.items() if v is not None}


def env_update(env: Mapping[str, str] | None, unset: Sequence[str]) -> dict[str, Any]:
    if env is not None and not isinstance(env, Mapping):
        raise SandboxError("Pass a mapping of environment variable names to strings.")
    if isinstance(unset, (str, bytes)) or not isinstance(unset, Sequence):
        raise SandboxError("Pass a list of variable names to unset.")
    values, removed = dict(env or {}), list(unset)
    if not values and not removed:
        raise SandboxError("Specify at least one environment variable to set or unset.")
    for name in (*values, *removed):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name.startswith("VMPAL_"):
            raise SandboxError("Use valid environment variable names outside the reserved VMPAL_ prefix.")
    if not values.keys().isdisjoint(removed):
        raise SandboxError("Cannot set and unset the same environment variable.")
    total = 0
    for name, value in values.items():
        if not isinstance(value, str) or "\0" in value:
            raise SandboxError("Environment variable values must be strings without NUL characters.")
        try:
            size = len(name) + 1 + len(value.encode())
        except UnicodeError:
            raise SandboxError("Environment variable values must be valid UTF-8.") from None
        total += size
        if size > 128 << 10 or total > 1 << 20:
            raise SandboxError("Limit environment changes to 128 KiB per variable and 1 MiB in total.")
    return {"env": values, "unset": removed}


def policy(client: Client, allow_domains: Sequence[str], secrets: Sequence[str], network: str = "off") -> dict[str, Any]:
    for name, values in (("allow_domains", allow_domains), ("secrets", secrets)):
        if (not isinstance(values, (list, tuple)) or
                any(not isinstance(value, str) or not value.strip() for value in values)):
            raise SandboxError(f"{name} must be a list of nonempty strings.")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) for name in secrets):
        raise SandboxError("Use variable names only in secrets. Keep their values on the host.")
    if not allow_domains:
        if secrets:
            raise SandboxError("Specify allow_domains when requesting secrets.")
        return {}
    if network != "off":
        raise SandboxError("Use allow_domains on its own without network='internet'.")
    if not client.keyed:
        raise SandboxError("For allow_domains or secrets, set VMPAL_V1_API_URL and VMPAL_API_KEY from Settings or Fleet.")
    fields: dict[str, Any] = {"network_policy": {"block_all": True, "allow_domains": list(allow_domains)}}
    if secrets:
        fields["secrets"] = list(secrets)
    return fields


def create(client: Client, options: dict[str, Any], timeout: float, policy_fields: dict[str, Any],
           extra: dict[str, Any], deadline: float, capacity_retry: float, retry_cancel: threading.Event | None) -> dict[str, Any]:
    if options["network"] not in ("off", "internet"):
        raise SandboxError('network must be "off" or "internet".')
    if not math.isfinite(timeout) or timeout <= 0:
        raise SandboxError("timeout must be positive.")
    body: dict[str, Any] = {
        **extra,
        "image": options["image"], "wait_seconds": 0, "idempotency_key": options.get("idempotency_key") or uuid.uuid4().hex,
        "create_timeout_seconds": math.ceil(timeout),
        "lifecycle_policy": {**extra["lifecycle_policy"], "idle_expiry_seconds": options.get("idleSeconds", 1800),
                             "timeout_seconds": options.get("lifetimeSeconds", 43200)},
    }
    if policy_fields:
        body.update(policy_fields)
    elif options["network"] == "off":
        body["network_policy"] = {"block_all": True}
    if "name" in options:
        body["name"] = options["name"]
    if "cpus" in options:
        body["cpu"] = options["cpus"] / 2
    if "memoryMB" in options:
        body["memory_mib"] = options["memoryMB"]
    if "diskGB" in options:
        body["disk_mib"] = options["diskGB"] * 1024
    if "platform" in options:
        body["cpu_arch"] = options["platform"].removeprefix("linux/")
    return info(client.submit_create("/sandboxes", body, deadline, capacity_retry, retry_cancel))


def wait_ready(client: Client, path: str, left: float) -> dict[str, Any]:
    query = {"wait": "running", "timeout_ms": max(0, min(25000, int(left * 1000) - 250))}
    return info(client.call("GET", path, query, timeout=min(left, 35), again=True))


def sandboxes(client: Client) -> Iterator[dict[str, Any]]:
    query: dict[str, Any] = {}
    seen: set[str] = set()
    while True:
        page = client.call("GET", "/sandboxes", query, again=True)
        for item in page["sandboxes"]:
            yield info(item)
        cursor = page.get("next_cursor")
        if not cursor:
            return
        if cursor in seen:
            raise SandboxError("VMPal returned a repeated sandbox list cursor.")
        seen.add(cursor)
        query = {"cursor": cursor}


def connect(client: Client, name: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", name) and name not in ("search", "batch-wait"):
        try:
            return client.call("GET", "/sandboxes/" + segment(name), again=True)["id"]
        except SandboxError as error:
            if error.status not in (400, 404):
                raise
    matches = [box["id"] for box in sandboxes(client) if box.get("name") == name and box["state"] != "deleted"]
    if not matches:
        raise SandboxError(f"No such sandbox: {name}.", 404)
    if len(matches) > 1:
        raise SandboxError(f"Several sandboxes are named {name}. Connect by ID instead.", 409)
    return matches[0]


def absolute(path: str) -> str:
    if not path or re.search(r"[\r\n\0]", path) or ".." in path.split("/"):
        raise SandboxError("Invalid sandbox path.")
    return posixpath.normpath(posixpath.join("/workspace", path))


class Process:
    """Translate the toolbox's process and log cursor into Command updates."""

    def __init__(self, client: Client, toolbox: str, request: dict[str, Any], wait: int):
        if request.get("outputLimit") is not None:
            raise SandboxError("output_limit isn't supported by the sandbox toolbox.")
        stdin = request.get("stdin")
        body = {"kind": "exec", "argv": request["command"], "cwd": absolute(request.get("cwd") or "/workspace"),
                "timeoutMs": math.ceil(request["timeoutSeconds"] * 1000), "stdin": "open" if stdin else "closed",
                "keepLogs": "on_exit_ttl"}
        for key in ("env", "user"):
            if request.get(key) is not None:
                body[key] = request[key]
        # Starting a process is not idempotent. Only log and status reads may be retried.
        query = {"waitMs": 0 if stdin else wait * 1000, "logs": "text"}
        response = client.call("POST", toolbox + "/processes", query, body)
        self._bind(client, toolbox + "/processes", response["id"])
        page = response.pop("logs", None)
        self._terminal = response if response["state"] == "terminal" else None
        try:
            if stdin and not self._terminal:
                try:
                    client.call("POST", self.path + "/stdin", body={"data": stdin, "eof": True})
                except SandboxError as error:
                    if error.status != 409:  # The process may already have closed its input.
                        raise
            self.first = self._update(page or {})
        except BaseException:
            with suppress(SandboxError):
                self.cancel()
            raise

    def _bind(self, client: Client, base: str, process_id: str) -> None:
        self.client = client
        self.path = base + "/" + segment(process_id)
        self.cancelled = False
        self.cursor = "0"
        self.id = process_id

    @classmethod
    def connect(cls, client: Client, base: str, process_id: str) -> Process:
        """Reuse the command reader without submitting another launch."""
        process = cls.__new__(cls)
        process._bind(client, base, process_id)
        process._terminal = None
        process.first = process._update({})
        return process

    def _update(self, page: dict[str, Any]) -> dict[str, Any]:
        update: dict[str, Any] = {"jobId": self.id, "state": "running",
                                 "chunks": [(f["channel"], f["data"]) for f in page.get("frames", [])],
                                 "truncated": int(page.get("firstAvailableCursor", 0)) > int(self.cursor) or
                                              self.cursor == "0" and page.get("truncatedHead", False)}
        self.cursor = page.get("nextCursor") or self.cursor
        if not page.get("eof"):
            return update
        status = self._terminal or self.client.call("GET", self.path, again=True)
        reason, code = status.get("reason"), status.get("exitCode")
        if reason == "timed_out":
            state, reason = "timedOut", "Timed out"
        elif self.cancelled:
            state, reason = "cancelled", "Cancelled"
        else:
            state = "succeeded" if code == 0 else "failed"
            reason = status.get("signal") or ""
        update.update(state=state, exitCode=code, reason=reason)
        if status.get("startedAt") and status.get("exitedAt"):
            # Python 3.10 doesn't accept Go's variable-length fractional seconds.
            with suppress(ValueError):
                start, end = (datetime.fromisoformat(re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"),
                                                            status[k].replace("Z", "+00:00"))) for k in ("startedAt", "exitedAt"))
                update["durationSeconds"] = (end - start).total_seconds()
        return update

    def running(self) -> bool:
        if not self._terminal:
            status = self.client.call("GET", self.path, again=True)
            if status["state"] != "terminal":
                return True
            self._terminal = status
        return False

    def poll(self, wait: bool) -> dict[str, Any]:
        query = {"cursor": self.cursor, "encoding": "text"}
        try:
            page = self.client.call("GET", self.path + "/logs", query, again=True)
        except SandboxError as error:
            if error.status != 409 or self.cursor == "0":
                raise
            # The log buffer rolled past our cursor. Continue at its oldest remaining frame.
            self.cursor = query["cursor"] = "0"
            page = self.client.call("GET", self.path + "/logs", query, again=True)
            page["truncatedHead"] = True
        if wait and not page["eof"] and not page["frames"]:
            time.sleep(0.2)
        return self._update(page)

    def cancel(self) -> None:
        if self._terminal or self.cancelled:
            return
        try:
            self.client.call("POST", self.path + "/signals",
                             body={"signal": "SIGTERM", "escalateAfterMs": 5000, "escalateTo": "SIGKILL"})
            self.cancelled = True
        except SandboxError as error:
            if error.status != 409:
                raise


def _tar(client: Client, toolbox: str, transfer: Transfer, *args: str) -> None:
    transfer.check()
    wait = 25 if transfer.cancel is None else 0
    process = Process(client, toolbox, {"command": ["tar", *args], "cwd": "/", "timeoutSeconds": 600}, wait)
    answer = process.first
    errors = []
    while True:
        errors.extend(data for channel, data in answer["chunks"] if channel == "stderr")
        if answer["state"] != "running":
            break
        try:
            transfer.check()
            answer = process.poll(True)
        except BaseException:
            with suppress(SandboxError):
                process.cancel()
            raise
    if answer["state"] != "succeeded":
        raise SandboxError("Folder transfers need tar in the sandbox. " + "".join(errors)[-2000:])


@contextmanager
def _temporary_archive(client: Client, toolbox: str) -> Iterator[str]:
    scratch = "/tmp/.vmpal-" + uuid.uuid4().hex + ".tar"
    try:
        yield scratch
    finally:
        with suppress(SandboxError):
            client.call("DELETE", toolbox + "/files", {"path": scratch}, again=True)


def upload(client: Client, toolbox: str, item: Path, folder: str, name: str, transfer: Transfer) -> None:
    path = absolute(folder)
    upload_path = toolbox + "/files/upload"
    if name:
        def write(send: Callable[[bytes], None]) -> None:
            with item.open("rb") as stream:
                while chunk := stream.read(CHUNK):
                    send(chunk)

        target = absolute(posixpath.join(path, name))
        client.upload(upload_path, {"path": target, "atomic": "true"}, write, multipart=True, transfer=transfer)
        client.call("POST", toolbox + "/files/permissions", {"path": target, "mode": f"{item.stat().st_mode & 0o777:04o}"})
    else:
        with _temporary_archive(client, toolbox) as scratch:
            client.upload(upload_path, {"path": scratch, "atomic": "true"}, lambda send: _archive.pack(item, "", send),
                          multipart=True, transfer=transfer)
            transfer.check()
            client.call("POST", toolbox + "/files/folder", {"path": path})
            _tar(client, toolbox, transfer, "-xf", scratch, "-C", path)


def download(client: Client, toolbox: str, source: str, folder: Path, transfer: Transfer) -> None:
    path = absolute(source)
    metadata = client.call("GET", toolbox + "/files/info", {"path": path}, again=True)
    download_path = toolbox + "/files/download"
    if not metadata["isDir"]:
        target = folder / "file"
        with target.open("xb") as stream, closing(client.download(download_path, {"path": path}, transfer=transfer)) as chunks:
            for chunk in chunks:
                stream.write(chunk)
        if metadata.get("permissions"):
            target.chmod(int(metadata["permissions"], 8) & 0o777)
    else:
        parent, name = posixpath.split(path)
        if not name:
            raise SandboxError("Choose a folder inside the sandbox to download.")
        with _temporary_archive(client, toolbox) as scratch:
            _tar(client, toolbox, transfer, "-cf", scratch, "-C", parent, "./" + name)
            with closing(client.download(download_path, {"path": scratch}, transfer=transfer)) as chunks:
                _archive.unpack(chunks, folder)
