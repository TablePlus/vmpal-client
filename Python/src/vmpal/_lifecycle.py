"""Persistent Linux sandbox lifecycle and client-owned disks."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence, TypedDict, TypeVar

from . import _fleet
from ._client import Client, SandboxError


@dataclass(frozen=True)
class Image:
    """A disk captured on a local or Fleet host. Pass its ID to Sandbox.create."""

    id: str
    name: str
    status: str
    disk_mib: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Volume:
    """A named disk independent of the sandbox that mounts it."""

    id: str
    name: str
    status: str
    size_gib: int
    type: str
    created_at: str
    updated_at: str


class VolumeMount(TypedDict):
    """Mount one disk by ID or name at /mnt/<name>, except /mnt/scratch."""

    volume: str
    mount_path: str


def _resource(value: str) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value)
            or value in (".", "..", "search")):
        raise SandboxError("Invalid image or volume ID or name.")
    return value


def _image(item: dict[str, Any]) -> Image:
    return Image(_resource(item["id"]), item["name"], item["status"], item["disk_mib"],
                 item.get("created_at", ""), item.get("updated_at", ""))


def _volume(item: dict[str, Any]) -> Volume:
    return Volume(_resource(item["id"]), item["name"], item["status"], item["size_gib"],
                  item.get("type", "disk"), item.get("created_at", ""), item.get("updated_at", ""))


def _storage(client: Client) -> Client:
    if not client.keyed:
        raise SandboxError("Use a Settings key for volumes or a Settings or Fleet key for disk images.")
    return client


_T = TypeVar("_T", Image, Volume)


def _list(client: Client, kind: str, decode: Callable[[dict[str, Any]], _T]) -> list[_T]:
    result: list[_T] = []
    seen: set[str] = set()
    query: dict[str, Any] = {}
    while True:
        page = client.call("GET", "/" + kind, query, again=True)
        result.extend(decode(item) for item in page[kind])
        cursor = page.get("next_cursor")
        if not cursor:
            return result
        if cursor in seen:
            raise SandboxError(f"VMPal returned a repeated {kind} list cursor.")
        seen.add(cursor)
        query = {"cursor": cursor}


def _policy(idle_seconds: int | None, lifetime_seconds: int | None, wake_on_request: bool | None,
            on_timeout: str | None, on_idle_timeout: str | None) -> dict[str, Any]:
    for action in (on_timeout, on_idle_timeout):
        if action not in (None, "stop", "pause", "delete"):
            raise SandboxError("Expiry action must be stop, pause or delete.")
    policy = {"idle_expiry_seconds": idle_seconds, "timeout_seconds": lifetime_seconds,
              "wake_on_request": wake_on_request, "on_timeout": on_timeout, "on_idle_timeout": on_idle_timeout}
    return {key: value for key, value in policy.items() if value is not None}


def create_fields(client: Client, *, persistent: bool, volumes: Sequence[VolumeMount],
                  wake_on_request: bool, on_timeout: str | None, on_idle_timeout: str | None,
                  env: Mapping[str, str] | None, labels: Mapping[str, str] | None, user: str | None) -> dict[str, Any]:
    if not isinstance(volumes, (list, tuple)) or len(volumes) > 1:
        raise SandboxError("A sandbox can mount one disk volume.")
    if not isinstance(persistent, bool) or not isinstance(wake_on_request, bool):
        raise SandboxError("persistent and wake_on_request must be booleans.")
    if not client.keyed and (persistent or wake_on_request or volumes or any(
            v is not None for v in (env, labels, user, on_timeout, on_idle_timeout))):
        raise SandboxError("For persistence, volumes, lifecycle settings, env, labels or user, "
                           "set VMPAL_V1_API_URL and VMPAL_API_KEY.")
    actions = (on_timeout, on_idle_timeout)
    if not persistent and (wake_on_request or "stop" in actions or "pause" in actions):
        raise SandboxError("wake_on_request, stop and pause require persistent=True.")
    extra: dict[str, Any] = {}
    if persistent:
        extra["persistent"] = True
    if volumes:
        mount = volumes[0]
        if "pause" in actions:
            raise SandboxError("A sandbox with a volume cannot pause.")
        if (not isinstance(mount, Mapping) or set(mount) != {"volume", "mount_path"}
                or not isinstance(mount["mount_path"], str) or mount["mount_path"] == "/mnt/scratch"
                or not re.fullmatch(r"/mnt/[A-Za-z0-9][A-Za-z0-9._-]{0,63}", mount["mount_path"])):
            raise SandboxError("Use a writable volume and mount_path /mnt/<name> other than /mnt/scratch.")
        extra["volumes"] = [{"volume": _resource(mount["volume"]), "mount_path": mount["mount_path"]}]
    if env is not None:
        extra["env"] = dict(env)
    if labels is not None:
        extra["labels"] = dict(labels)
    if user is not None:
        extra["user"] = user
    extra["lifecycle_policy"] = _policy(None, None, wake_on_request or None, on_timeout, on_idle_timeout)
    return extra


def deadline(timeout: float) -> float:
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise SandboxError("timeout must be positive.")
    return time.monotonic() + timeout


class LifecycleMixin:
    """Operations on Linux images accessed through a Settings or Fleet key."""

    id: str
    _client: Client
    _toolbox: str | None
    _path: str

    def _check_lifecycle(self) -> None:
        if not self._toolbox:
            raise SandboxError("Lifecycle requires a Linux image with a Settings or Fleet key, "
                               "not a VM clone or native connection.")

    def _wait_for(self, target: str, until: float) -> None:
        wait = "running" if target == "ready" else target
        # Poll other transitions more often. A failed restart can restore the original state with an error.
        poll_ms = 25000 if target == "deleted" else 1000
        while True:
            left = until - time.monotonic()
            if left <= 0:
                raise SandboxError(f"Timed out waiting for sandbox state {target}.")
            query = {"wait": wait, "timeout_ms": max(0, min(poll_ms, int(left * 1000) - 250))}
            data = self._client.call("GET", self._path, query, timeout=min(left, 35), again=True,
                                     deadline=until if target == "deleted" else None)
            if not isinstance(data, dict) or data.get("id") != self.id:
                raise SandboxError("VMPal returned a different sandbox ID.")
            if target == "deleted":
                # The SDK's normalized state is already "deleted" during volume detach.
                # A lost Fleet sandbox is no longer available to this client.
                status = data.get("status") or data.get("state")
                if status in ("deleted", "lost"):
                    return
                if status != "deleting":
                    message = data.get("error") or "VMPal could not confirm deletion."
                    raise SandboxError(self._client.redacted(str(message)))
            else:
                info = _fleet.info(data)
                if info.get("error"):
                    raise SandboxError(self._client.redacted(str(info["error"])))
                if info["state"] == target:
                    return
                if info["state"] not in ("creating", "pausing", "stopping"):
                    raise SandboxError(f"Expected sandbox state {target}, got {info['state']}.")
            time.sleep(max(0, min(0.05, until - time.monotonic())))

    def _transition(self, action: str, target: str, timeout: float) -> None:
        self._check_lifecycle()
        until = deadline(timeout)
        # A timeout stops the wait. Never replay the mutation or delete a pre-existing disk.
        accepted = self._client.call("POST", f"{self._path}/{action}", body={}, timeout=min(timeout, 60))
        if accepted.get("id") != self.id:
            raise SandboxError("VMPal accepted a transition for a different sandbox.")
        self._wait_for(target, until)

    def stop(self, *, timeout: float = 600) -> None:
        """Shut down a persistent sandbox, retaining the disk."""
        self._transition("stop", "stopped", timeout)

    def boot(self, *, timeout: float = 600) -> None:
        """Boot a stopped sandbox. Use start to run a command."""
        self._transition("start", "ready", timeout)

    def restart(self, *, timeout: float = 600) -> None:
        """Cold boot a running sandbox."""
        self._transition("restart", "ready", timeout)

    def pause(self, *, timeout: float = 600) -> None:
        """Freeze a running sandbox in memory."""
        self._transition("pause", "paused", timeout)

    def resume(self, *, timeout: float = 600) -> None:
        """Unfreeze a paused sandbox."""
        self._transition("resume", "ready", timeout)

    def set_lifecycle(self, *, idle_seconds: int | None = None, lifetime_seconds: int | None = None,
                      wake_on_request: bool | None = None, on_timeout: str | None = None,
                      on_idle_timeout: str | None = None) -> None:
        """Change only supplied fields. Set idle_seconds=-1 to disable idle expiry."""
        self._check_lifecycle()
        body = _policy(idle_seconds, lifetime_seconds, wake_on_request, on_timeout, on_idle_timeout)
        self._client.call("PATCH", self._path + "/lifecycle-policy", body=body)

    def reset_idle_timer(self) -> None:
        """Mark the sandbox active now."""
        self._check_lifecycle()
        self._client.call("POST", self._path + "/reset-idle-timer", body={})

    def set_labels(self, labels: Mapping[str, str]) -> None:
        """Replace all labels. Pass {} to clear them."""
        self._check_lifecycle()
        if not isinstance(labels, Mapping):
            raise SandboxError("Pass a mapping of labels.")
        self._client.call("PUT", self._path + "/labels", body={"labels": dict(labels)})

    def _fork_request(self, name: str | None, timeout: float) -> dict[str, Any]:
        self._check_lifecycle()
        body: dict[str, Any] = {"memory": False}
        if name is not None:
            body["name"] = name
        # The server copies the disk before acknowledging the fork.
        reply = self._client.call("POST", self._path + "/fork", body=body, timeout=timeout)
        child = reply.get("id")
        if (not isinstance(child, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", child) or child.startswith("vm_")
                or child == self.id or reply.get("forked_from") != self.id):
            raise SandboxError("Invalid fork identity returned by VMPal.")
        return reply

    def capture_image(self, name: str) -> Image:
        """Capture a persistent disk on its host. Pass image.id to Sandbox.create."""
        self._check_lifecycle()
        if _resource(name).startswith("vmpal-image-"):
            raise SandboxError("Invalid image name.")
        result = self._client.call("POST", self._path + "/images", body={"name": name}, timeout=600)
        image_id = _resource(result["id"])
        try:
            return _image(self._client.call("GET", "/images/" + image_id, again=True))
        except SandboxError as error:
            message = self._client.redacted(f"Captured image {image_id}, but could not read it.")
            raise SandboxError(message, error.status) from error


class StorageOperations:
    __slots__ = ()
    _client: Client

    def list_images(self) -> list[Image]:
        return _list(_storage(self._client), "images", _image)

    def get_image(self, id_or_name: str) -> Image:
        return _image(_storage(self._client).call("GET", "/images/" + _resource(id_or_name), again=True))

    def delete_image(self, id_or_name: str) -> None:
        """Permanently delete a saved image by ID or name."""
        _storage(self._client).call("DELETE", "/images/" + _resource(id_or_name))

    def create_volume(self, name: str, size_gib: int | None = None) -> Volume:
        """Create a local writable disk. The optional size is 1 to 512 GiB."""
        if _resource(name).startswith("vol_"):
            raise SandboxError("Invalid volume name.")
        body: dict[str, Any] = {"name": name}
        if size_gib is not None:
            if type(size_gib) is not int or not 1 <= size_gib <= 512:
                raise SandboxError("Volume size must be 1 to 512 GiB.")
            body["size_gib"] = size_gib
        return _volume(_storage(self._client).call("POST", "/volumes", body=body))

    def list_volumes(self) -> list[Volume]:
        return _list(_storage(self._client), "volumes", _volume)

    def get_volume(self, id_or_name: str) -> Volume:
        return _volume(_storage(self._client).call("GET", "/volumes/" + _resource(id_or_name), again=True))

    def delete_volume(self, id_or_name: str) -> None:
        """Permanently delete an unattached disk by ID or name. Avoid replaying a deletion by name."""
        _storage(self._client).call("DELETE", "/volumes/" + _resource(id_or_name))
