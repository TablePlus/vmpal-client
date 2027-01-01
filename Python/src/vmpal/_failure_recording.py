"""Opt-in failure artifacts. Never serialize guest strings or exception messages."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from ._client import SandboxError

if TYPE_CHECKING:
    from ._computer import Computer
    from ._recordings import Recording


def _layout(tree: dict[str, Any]) -> dict[str, Any]:
    # Keep useful geometry without copying arbitrary UI strings, refs or URLs.
    def controls(items: Any) -> list[dict[str, Any]]:
        result = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            control = {k: item[k] for k in ("x", "y", "width", "height") if type(item.get(k)) is int}
            if item.get("role") in ("button", "text field", "checkbox", "link", "menu", "list", "image", "tab", "slider"):
                control["role"] = item["role"]
            result.append(control)
        return result

    windows = []
    for window in tree.get("windows", []):
        if not isinstance(window, dict):
            continue
        row: dict[str, Any] = {"elements": controls(window.get("elements"))}
        box = window.get("box")
        if isinstance(box, list) and len(box) == 4 and all(type(n) is int for n in box):
            row["box"] = box
        windows.append(row)
    screen = tree.get("screen", {})
    prompt = tree.get("prompt")
    return {
        "screen": {k: screen[k] for k in ("width", "height") if type(screen.get(k)) is int},
        "windows": windows,
        "prompt": {"elements": controls(prompt.get("elements")) if isinstance(prompt, dict) else []},
        "shell": controls(tree.get("shell")),
    }


def _save(ui: Computer, root: Path, clip: Recording | None, include_tree: bool) -> None:
    report = ui.capture_failure()
    folder = Path(tempfile.mkdtemp(prefix="vmpal-failure-", dir=root))
    missing = list(report.unavailable)

    def save(filename: str, data: bytes) -> None:
        path = folder / filename
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
        except OSError:
            path.unlink(missing_ok=True)
            raise

    if report.screenshot is not None:
        try:
            save("screenshot.png", report.screenshot)
        except OSError:
            missing.append("screenshot")
    if include_tree and report.tree is not None:
        try:
            save("tree.json", json.dumps(_layout(report.tree)).encode())
        except Exception:
            missing.append("tree")
    if clip is not None and clip.state == "ready":
        try:
            video = ui.recordings.download(clip.id)
            if len(video) != clip.bytes:
                raise ValueError("Incomplete recording.")
            save("recording.mp4", video)
        except Exception:
            missing.append("recording")
    else:
        missing.append("recording")

    # Explicit allowlist. Neither the raw command result nor the UI tree belongs here.
    metadata = {
        "capturedAt": report.captured_at.isoformat(),
        "steps": [{"action": step.action, "elapsedMs": step.elapsed_ms, "ok": step.ok} for step in report.steps],
        "unavailable": missing,
    }
    save("diagnostics.json", json.dumps(metadata, indent=2).encode())


@contextmanager
def record_on_failure(ui: Computer, directory: str | os.PathLike[str], *, fps: int, max_seconds: int,
                      cursor: bool, include_tree: bool) -> Iterator[None]:
    if not isinstance(include_tree, bool):
        raise SandboxError("include_tree must be a boolean.")
    if not os.fspath(directory).strip() or not Path(directory).is_dir():
        raise SandboxError("Specify an existing directory for failure artifacts.")
    root = Path(directory).resolve(strict=True)
    started = ui.recordings.start(fps=fps, max_seconds=max_seconds, cursor=cursor)
    failed = True
    try:
        yield
        failed = False
    finally:
        # Stop is idempotent. A lost reply may already have finalized the clip.
        clip = None
        try:
            for _ in range(2):
                with suppress(Exception):
                    clip = ui.recordings.stop(started.id)
                    break
            if failed:
                with suppress(Exception):
                    _save(ui, root, clip, include_tree)
        finally:
            try:
                ui.recordings.delete(started.id)
            except Exception:
                if not failed:
                    raise SandboxError("Could not discard the recording. Check this clone's recordings.") from None
