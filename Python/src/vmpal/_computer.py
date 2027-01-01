from __future__ import annotations

import json
import os
import re
import unicodedata
import uuid
from collections import deque
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from time import monotonic_ns
from typing import TYPE_CHECKING, Any, Literal, Optional

from . import _fleet
from ._client import Client, SandboxError
from ._failure_recording import record_on_failure
from ._recordings import Recordings

if TYPE_CHECKING:
    from ._sandbox import Result

_Modifiers = list[str] | tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DesktopStep:
    """One completed desktop request. A lost reply counts as unacknowledged."""

    action: str
    elapsed_ms: int
    ok: bool


@dataclass(frozen=True, slots=True)
class FailureDiagnostics:
    """In-memory evidence from capture_failure(). Review raw fields before sharing."""

    captured_at: datetime
    unavailable: tuple[str, ...]
    steps: tuple[DesktopStep, ...]
    screenshot: bytes | None = field(repr=False)
    tree: dict[str, Any] | None = field(repr=False)
    result: Result | None = field(repr=False)


def _integer(value: int, field: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise SandboxError(f"{field} must be an integer from {low} to {high}.")
    return value


def _required(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SandboxError(f"Specify a nonempty {field}.")
    return value


def _timeout(timeout_ms: int) -> int:
    return _integer(timeout_ms, "timeout_ms", 1, 30000)


def _label(value: str, field_name: str) -> str:
    _required(value, field_name)
    try:
        if len(value) > 4096 or len(value.encode("utf-8")) > 4096:
            raise SandboxError(f"The {field_name} exceeds 4096 UTF-8 bytes.")
    except UnicodeEncodeError:
        raise SandboxError(f"The {field_name} must be valid Unicode.") from None
    return value


def _element_options(name: str, role: str | None, timeout_ms: int) -> dict[str, Any]:
    options: dict[str, Any] = {"name": _label(name, "name"), "timeoutMs": _timeout(timeout_ms)}
    if role is not None:
        options["role"] = _label(role, "role")
    return options


def _checked_reply(action: str, result: Any, *, jpeg: bool = False) -> Any:
    if action == "screenshot":
        signature = b"\xff\xd8\xff" if jpeg else b"\x89PNG\r\n\x1a\n"
        if not isinstance(result, bytes) or not result.startswith(signature):
            raise SandboxError(f"VMPal did not return a {'JPEG' if jpeg else 'PNG'} screenshot.")
    elif action == "tree":
        if not isinstance(result, dict):
            raise SandboxError("VMPal returned an invalid accessibility tree.")
    elif action == "position":
        if not isinstance(result, dict) or any(type(result.get(k)) is not int or result[k] < 0 for k in ("x", "y")):
            raise SandboxError("VMPal returned an invalid pointer position.")
    elif not isinstance(result, dict) or result.get("ok") is not True:
        raise SandboxError("VMPal could not apply the input.")
    elif action == "waitForElement":
        element = result.get("element")
        if not isinstance(element, dict) or any(not isinstance(element.get(k), str) or not element[k].strip()
                                               for k in ("ref", "role")):
            raise SandboxError("VMPal returned an invalid element.")
        return element
    return result


class Computer:
    """Control a VM clone or a Linux display after start_desktop(). Coordinates are pixels in the screenshot.

    Requires an updated VMPal on the host. Use the same Computer for
    reading an element and acting on its ref, and for both halves of a gesture.
    Release held input in a finally block. The host also releases it after
    15 seconds without further input.
    """

    def __init__(self, sandbox_id: str, *, _client: Optional[Client] = None):
        self._client = _client or Client.current()
        self.recordings = Recordings(sandbox_id, _client=self._client)
        desktop = sandbox_id.startswith("vm_") or (self._client.keyed and re.fullmatch(r"[0-9a-f]{12}", sandbox_id))
        self._path = "/sandboxes/" + _fleet.segment(sandbox_id) + "/computer" if desktop else None
        self._session = str(uuid.uuid4()) if self._path else None
        self._steps: deque[DesktopStep] = deque(maxlen=32)
        self._steps_lock = Lock()

    def _call(self, action: str, *, _record: bool = True, **fields: Any) -> Any:
        if not self._path:
            raise SandboxError("Use a VM clone or a Linux image with a Settings or Fleet key and start_desktop().")
        # An input event can have taken effect even when its response was lost.
        body = {"action": action, "session": self._session, **fields}
        started = monotonic_ns()
        ok = False
        try:
            response = self._client.call("POST", self._path, body=body, raw=action == "screenshot")
            result = _checked_reply(action, response, jpeg=fields.get("format") == "jpeg")
            ok = True
            return result
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise SandboxError("VMPal returned an invalid desktop response.") from None
        finally:
            # Actions are SDK constants. Never retain arguments, responses or exceptions.
            if _record:
                elapsed_ms = (monotonic_ns() - started) // 1_000_000
                with self._steps_lock:
                    self._steps.append(DesktopStep(action, elapsed_ms, ok))

    def screenshot(self, *, region: tuple[int, int, int, int] | list[int] | None = None,
                   max_width: int | None = None, format: Literal["png", "jpeg"] = "png",
                   quality: int | None = None, cursor: bool = False) -> bytes:
        """Return PNG or JPEG bytes. Crop (left, top, right, bottom) before scaling down.

        Use default screenshot pixels for region and clicks. JPEG quality ranges from 1 to 100.
        Set cursor=True to mark the last pointer position sent by VMPal.
        """
        fields: dict[str, Any] = {}
        if region is not None:
            if not isinstance(region, (tuple, list)) or len(region) != 4:
                raise SandboxError("Use a region of (left, top, right, bottom).")
            rect = [_integer(point, "region coordinate", 0, 65535) for point in region]
            if rect[0] >= rect[2] or rect[1] >= rect[3]:
                raise SandboxError("The screenshot region must have positive width and height.")
            fields["region"] = rect
        if max_width is not None:
            fields["maxWidth"] = _integer(max_width, "max_width", 1, 8192)
        if format not in ("png", "jpeg"):
            raise SandboxError("The screenshot format must be png or jpeg.")
        if format == "jpeg":
            fields["format"] = format
        if quality is not None:
            if format != "jpeg":
                raise SandboxError("Quality requires JPEG format.")
            fields["quality"] = _integer(quality, "quality", 1, 100)
        if type(cursor) is not bool:
            raise SandboxError("cursor must be a boolean.")
        if cursor:
            fields["cursor"] = True
        return self._call("screenshot", **fields)

    def tree(self) -> dict[str, Any]:
        """Read the guest accessibility tree, where supported by VMPal Tools."""
        return self._call("tree")

    def record_on_failure(self, directory: str | os.PathLike[str], *, fps: int = 5, max_seconds: int = 600,
                          cursor: bool = True, include_tree: bool = False) -> AbstractContextManager[None]:
        """Record a with block. On failure save private evidence under directory and re-raise.

        Use an existing directory on the caller. Video and screenshots may contain secrets.
        include_tree also saves the desktop layout without arbitrary guest text.
        """
        return record_on_failure(self, directory, fps=fps, max_seconds=max_seconds, cursor=cursor, include_tree=include_tree)

    def capture_failure(self, result: Result | None = None) -> FailureDiagnostics:
        """Capture the screen and UI tree independently. Keep an optional command result locally.

        steps lists up to 32 completed requests on this handle before capture,
        oldest first. Missing artifacts are listed in unavailable. Nothing is saved to disk.
        The screenshot, tree and command output may contain sensitive data.
        """
        with self._steps_lock:
            captured_at = datetime.now(timezone.utc)
            steps = tuple(self._steps)
        unavailable = []
        try:
            screenshot = self._call("screenshot", _record=False)
        except Exception:
            screenshot = None
            unavailable.append("screenshot")
        try:
            tree = self._call("tree", _record=False)
        except Exception:
            tree = None
            unavailable.append("tree")
        return FailureDiagnostics(captured_at, tuple(unavailable), steps, screenshot, tree, result)

    def display(self) -> dict[str, int]:
        """Get the guest display's width and height in screenshot pixels."""
        screen = self.tree().get("screen")
        if not isinstance(screen, dict) or any(type(screen.get(k)) is not int or screen[k] <= 0 for k in ("width", "height")):
            raise SandboxError("VMPal returned an invalid display size.")
        return screen

    def windows(self) -> list[dict[str, Any]]:
        """List guest windows from front to back."""
        return self._windows(self.tree())

    @staticmethod
    def _windows(tree: dict[str, Any]) -> list[dict[str, Any]]:
        windows = tree.get("windows")
        if not isinstance(windows, list) or any(not isinstance(w, dict) for w in windows):
            raise SandboxError("VMPal returned an invalid window list.")
        return windows

    def find(self, name: str | None = None, role: str | None = None, *, contains: str | None = None,
             state: str | None = None, window_id: str | None = None) -> list[dict[str, Any]]:
        """Match all filters in a fresh tree. Only window_id is case-sensitive.

        contains searches the element name. The other filters match exactly.
        Specifying window_id excludes prompts and the desktop shell.
        """
        filters = {k: _required(v, k).casefold() for k, v in (("name", name), ("role", role)) if v is not None}
        if contains is not None:
            contains = _required(contains, "contains").casefold()
        if state is not None:
            state = _required(state, "state").casefold()
        if window_id is not None:
            _required(window_id, "window_id")
        tree = self.tree()
        groups = [w.get("elements", []) for w in self._windows(tree) if window_id is None or w.get("id") == window_id]
        if window_id is None:
            prompt = tree.get("prompt") or {}
            if not isinstance(prompt, dict):
                raise SandboxError("VMPal returned an invalid prompt.")
            groups.insert(0, prompt.get("elements", []))
            groups.append(tree.get("shell", []))
        matches = []
        for group in groups:
            if not isinstance(group, list):
                raise SandboxError("VMPal returned an invalid element list.")
            for item in group:
                if not isinstance(item, dict) or not isinstance(item.get("ref"), str) or not item["ref"].strip():
                    continue
                if not all(isinstance(item.get(k), str) and item[k].casefold() == value for k, value in filters.items()):
                    continue
                if contains is not None and (not isinstance(item.get("name"), str) or contains not in item["name"].casefold()):
                    continue
                if state is not None:
                    states = item.get("states")
                    if not isinstance(states, list) or not any(isinstance(s, str) and s.casefold() == state for s in states):
                        continue
                matches.append(item)
        return matches

    def wait_for_element(self, name: str, *, role: str | None = None, timeout_ms: int = 10000) -> dict[str, Any]:
        """Wait for a unique, actionable element and return its current reference and attributes."""
        return self._call("waitForElement", **_element_options(name, role, timeout_ms))

    def smart_click(self, name: str, *, role: str | None = None, timeout_ms: int = 10000) -> None:
        """Wait for a unique, actionable control and click it once in the same host request."""
        self._call("smartClick", **_element_options(name, role, timeout_ms))

    def fill(self, name: str, value: str, *, role: str | None = None, timeout_ms: int = 10000) -> None:
        """Wait for a non-password field, replace its value once and verify the result.

        Pass an empty string to clear or up to 159 UTF-16 code units on one line.
        A verification failure may occur after typing.
        Guests truncate long values. Use set_value() for longer, unverified input.
        """
        if not isinstance(value, str):
            raise SandboxError("The element value must be a string.")
        if len(value) > 159 or sum(1 if ord(c) <= 0xffff else 2 for c in value) > 159:
            raise SandboxError("fill verifies up to 159 UTF-16 units. Use set_value() for longer, unverified input.")
        if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in value):
            raise SandboxError("Use a single line of text without control characters.")
        self._call("fill", value=value, **_element_options(name, role, timeout_ms))

    def wait_for_text(self, text: str, *, gone: bool = False, timeout_ms: int = 10000) -> None:
        """Wait for text to appear on the screen, or disappear when gone=True."""
        if len(_label(text, "text")) > 200:
            raise SandboxError("Specify up to 200 characters of text.")
        if type(gone) is not bool:
            raise SandboxError("gone must be a boolean.")
        self._call("waitForText", text=text, timeoutMs=_timeout(timeout_ms), **({"gone": True} if gone else {}))

    def wait_for_idle(self, *, timeout_ms: int = 10000) -> None:
        """Wait for the guest display to settle."""
        self._call("waitForIdle", timeoutMs=_timeout(timeout_ms))

    def click_element(self, ref: str) -> None:
        """Click an element by the ref from tree() or find()."""
        self._call("clickElement", ref=_required(ref, "ref"))

    def click_text(self, name: str) -> None:
        """Click a uniquely named element. VMPal rejects ambiguous matches."""
        self._call("clickElement", name=_required(name, "name"))

    def focus(self, ref: str) -> None:
        """Focus an editable field. Password fields are excluded."""
        self._call("focus", ref=_required(ref, "ref"))

    def set_value(self, ref: str, value: str) -> None:
        """Replace up to 5,000 characters on one line after VMPal confirms focus.

        An empty string clears the field. Password fields are excluded.
        """
        if not isinstance(value, str):
            raise SandboxError("The element value must be a string.")
        self._call("setValue", ref=_required(ref, "ref"), value=value)

    def position(self) -> dict[str, int]:
        """Get the last pointer coordinates VMPal sent, in screenshot pixels."""
        return self._call("position")

    def drag(self, from_x: int, from_y: int, to_x: int, to_y: int, duration_ms: int = 500) -> None:
        """Drag with the left mouse button over 50 to 5,000 milliseconds."""
        self._call("drag", fromX=_integer(from_x, "from_x", 0, 65535), fromY=_integer(from_y, "from_y", 0, 65535),
                   toX=_integer(to_x, "to_x", 0, 65535), toY=_integer(to_y, "to_y", 0, 65535),
                   durationMs=_integer(duration_ms, "duration_ms", 50, 5000))

    def mouse_down(self) -> None:
        """Press the left button at the pointer. Call mouse_up() in a finally block."""
        self._call("mouseDown")

    def mouse_up(self) -> None:
        """Release the left mouse button."""
        self._call("mouseUp")

    def click(self, x: int, y: int, *, button: Literal["left", "right", "middle"] = "left",
              count: int = 1, modifiers: _Modifiers = ()) -> None:
        """Click an original screenshot pixel. Send all clicks and modifiers in one request."""
        fields: dict[str, Any] = {"x": _integer(x, "x", 0, 65535), "y": _integer(y, "y", 0, 65535)}
        if button not in ("left", "right", "middle"):
            raise SandboxError("button must be left, right or middle.")
        if button != "left":
            fields["button"] = button
        _integer(count, "count", 1, 3)
        if count > 1:
            if button != "left":
                raise SandboxError("Only left clicks can repeat.")
            fields["count"] = count
        if (not isinstance(modifiers, (tuple, list)) or len(modifiers) > 4
                or any(key not in ("shift", "ctrl", "alt", "cmd") for key in modifiers)
                or len(set(modifiers)) != len(modifiers)):
            raise SandboxError("Use each modifier at most once from shift, ctrl, alt and cmd.")
        if modifiers:
            fields["modifiers"] = list(modifiers)
        self._call("click", **fields)

    def right_click(self, x: int, y: int, *, modifiers: _Modifiers = ()) -> None:
        self.click(x, y, button="right", modifiers=modifiers)

    def middle_click(self, x: int, y: int, *, modifiers: _Modifiers = ()) -> None:
        self.click(x, y, button="middle", modifiers=modifiers)

    def double_click(self, x: int, y: int, *, modifiers: _Modifiers = ()) -> None:
        self.click(x, y, count=2, modifiers=modifiers)

    def move(self, x: int, y: int) -> None:
        self._call("move", x=x, y=y)

    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None:
        """Scroll at (x, y) in wheel notches. Positive values scroll right and down."""
        self._call("scroll", x=x, y=y, deltaX=delta_x, deltaY=delta_y)

    def type(self, text: str) -> None:
        self._call("type", text=text)

    def press(self, key: str) -> None:
        """Press a key or chord, such as Enter or Ctrl+C."""
        self._call("press", key=key)

    def hold_key(self, key: str, duration_ms: int) -> None:
        """Have VMPal hold and release a key over 1 to 30,000 milliseconds."""
        self._call("holdKey", key=_required(key, "key"), durationMs=_integer(duration_ms, "duration_ms", 1, 30000))

    def key_down(self, key: str) -> None:
        """Hold a key until key_up(). Release it in a finally block."""
        self._call("keyDown", key=_required(key, "key"))

    def key_up(self, key: str) -> None:
        """Release a held key."""
        self._call("keyUp", key=_required(key, "key"))

    def release_input(self) -> None:
        """Release all keys and buttons held by this Computer."""
        self._call("releaseInput")
