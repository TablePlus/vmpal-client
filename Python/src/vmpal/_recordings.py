"""Screen recordings scoped to a VM clone."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from ._client import Client, SandboxError
from ._fleet import segment


@dataclass(frozen=True)
class Recording:
    """Metadata for a screen recording on the clone."""

    id: str
    state: Literal["recording", "ready", "failed"]
    started_at: str
    duration_ms: int
    bytes: int
    fps: int
    error: str | None = None


def _recording_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", value):
        raise SandboxError("Invalid recording ID.")
    return value


def _integer(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _metadata(item: Any, expected: str | None = None) -> Recording:
    if (not isinstance(item, dict) or (expected is not None and item.get("id") != expected)
            or item.get("state") not in ("recording", "ready", "failed") or not isinstance(item.get("startedAt"), str)
            or not _integer(item.get("fps"), 1, 12) or not _integer(item.get("bytes"), 0, 32 << 20)
            or not _integer(item.get("durationMs"), 0, 2**63 - 1)
            or ("error" in item and not isinstance(item["error"], str))):
        raise SandboxError("Invalid screen recording response.")
    try:
        if datetime.fromisoformat(item["startedAt"].replace("Z", "+00:00")).tzinfo is None:
            raise ValueError
    except ValueError:
        raise SandboxError("Invalid recording start time.") from None
    return Recording(_recording_id(item.get("id")), item["state"], item["startedAt"], item["durationMs"],
                     item["bytes"], item["fps"], item.get("error"))


class Recordings:
    """Manage MP4 videos on one VM clone. Download them before deleting the sandbox."""

    def __init__(self, sandbox_id: str, *, _client: Client | None = None):
        self._client = _client or Client.current()
        self._base = "/sandboxes/" + segment(sandbox_id) + "/recordings" if sandbox_id.startswith("vm_") else None

    def _call(self, method: str, suffix: str = "", **kwargs: Any) -> Any:
        if not self._base:
            raise SandboxError("Screen recording requires a VM clone. Use Sandbox.create_from_vm().")
        try:
            return self._client.call(method, self._base + suffix, **kwargs)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise SandboxError("Invalid screen recording response.") from None

    def start(self, *, fps: int = 5, max_seconds: int = 600, cursor: bool = True) -> Recording:
        """Start one recording at 1–12 FPS for up to 600 seconds."""
        if not _integer(fps, 1, 12) or not _integer(max_seconds, 1, 600):
            raise SandboxError("Use an integer fps from 1 to 12 and max_seconds from 1 to 600.")
        if not isinstance(cursor, bool):
            raise SandboxError("cursor must be a boolean.")
        return _metadata(self._call("POST", "/start", body={"fps": fps, "maxSeconds": max_seconds, "cursor": cursor}))

    def list(self) -> list[Recording]:
        """Return all recordings currently stored on this clone."""
        result = self._call("GET")
        if not isinstance(result, dict) or not isinstance(result.get("recordings"), list):
            raise SandboxError("Invalid recordings list.")
        recordings = [_metadata(item) for item in result["recordings"]]
        if len({item.id for item in recordings}) != len(recordings):
            raise SandboxError("Duplicate recording ID.")
        return recordings

    def get(self, recording_id: str) -> Recording:
        """Fetch the current state, duration and size."""
        return _metadata(self._call("GET", "/" + _recording_id(recording_id)), recording_id)

    def stop(self, recording_id: str) -> Recording:
        """Finalize a recording, or return its final state if it already stopped."""
        return _metadata(self._call("POST", "/" + _recording_id(recording_id) + "/stop", body={}), recording_id)

    def download(self, recording_id: str) -> bytes:
        """Download up to 32 MiB of MP4 video for a ready recording."""
        video = self._call("GET", "/" + _recording_id(recording_id) + "/download", raw="video", timeout=85)
        if len(video) < 12 or video[4:8] != b"ftyp":
            raise SandboxError("Invalid MP4 recording.")
        return video

    def delete(self, recording_id: str) -> None:
        """Remove a finished recording from the clone."""
        result = self._call("DELETE", "/" + _recording_id(recording_id))
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise SandboxError("Invalid recording delete response.")
