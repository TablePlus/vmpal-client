"""Computer Use over native discovery, local Settings and Fleet. No real VM needed."""

import contextlib
import json
import os
import unittest
import uuid
from datetime import timezone
from unittest import mock

from libraries import Server, scratch
from vmpal import DesktopStep, FailureDiagnostics, Result, Sandbox, SandboxError
from vmpal._client import _ENV_PAIRS


TREE = {
    "screen": {"width": 1920, "height": 1080},
    "prompt": {"elements": [{"ref": "prompt", "name": "Save", "role": "button"}]},
    "windows": [
        {"id": "w1", "app": "Editor", "title": "File", "flags": ["focused"], "elements": [
            {"ref": "field-1", "name": "Save", "role": "text field", "x": 9, "y": 5,
             "states": ["focused", "editable"]},
            {"ref": "field-2", "text": "Save", "role": "button"},
            {"ref": "cancel", "name": "Cancel", "role": "button"},
            {"name": "Save", "role": "button"},
        ]},
        {"id": "w2", "app": "Terminal", "title": "Shell"},
    ],
    "shell": [{"ref": "shell", "role": "button", "name": "SAVE"}],
}


class ComputerTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {k: "" for pair in _ENV_PAIRS for k in pair}))
        self.calls = []
        self.server = Server(stack.enter_context(scratch()), self.handle)
        stack.callback(self.server.stop)
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.server.path
        self.tree = TREE
        self.position = {"x": 0, "y": 12}
        self.wait_reply = {"ok": True, "element": {"ref": "cancel", "name": "Cancel", "role": "button"}}
        self.screenshot = b"\x89PNG\r\n\x1a\nprivate-image"
        self.prefix = "/v1"

    def handle(self, request, route):
        if request.command == "GET" and request.path == self.prefix + "/sandboxes/vm_box":
            return 200, {"id": "vm_box", "class": "vm", "state": "ready"}
        if request.command != "POST" or request.path != self.prefix + "/sandboxes/vm_box/computer":
            return 400, {"message": "Unexpected request " + route}
        body = json.loads(request.body())
        self.calls.append(body)
        if body["action"] == "position":
            return 200, self.position
        if body["action"] == "tree":
            return 200, self.tree
        if body["action"] == "screenshot":
            if self.screenshot is None:
                return 409, {"message": "private-message"}
            return 200, self.screenshot
        if body["action"] == "waitForElement":
            return 200, self.wait_reply
        if body.get("name") == "Save":
            return 409, {"message": "Ambiguous name"}
        if body.get("key") == "Lost" or body.get("name") == "Lost" or (body.get("count") == 2 and body["x"] == 99):
            request.close_connection = True
            return None
        return 200, {"ok": body.get("ref") != "stale"}

    def test_session_and_gestures_on_all_endpoints(self):
        sessions = set()
        for prefix in ("/v1", "", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                self.prefix = prefix
                if prefix != "/v1":
                    base = self.server.asked()[1]["url"].removesuffix("/v1")
                    os.environ.update(VMPAL_V1_API_URL=base + prefix, VMPAL_API_KEY=self.server.key)
                self.calls.clear()
                ui = Sandbox.connect("vm_box").computer
                other = Sandbox.connect("vm_box").computer
                os.environ["VMPAL_API_KEY"] = "changed"
                self.assertEqual(ui.display(), TREE["screen"])
                self.assertEqual(ui.windows(), TREE["windows"])
                self.assertEqual(ui.position(), self.position)
                field, = ui.find("sAVe", role="Text Field")
                ui.focus(field["ref"])
                ui.set_value(field["ref"], "")
                ui.click_element("cancel")
                ui.click_text("Cancel")
                self.assertEqual(ui.wait_for_element("Cancel", role="button"), self.wait_reply["element"])
                ui.smart_click("Cancel", timeout_ms=1)
                ui.fill("Search", "vmpal", role="text field", timeout_ms=30000)
                ui.fill("Search", "")
                ui.wait_for_text("Ready")
                ui.wait_for_text("Starting", gone=True, timeout_ms=2500)
                ui.wait_for_idle()
                self.assertEqual(ui.capture_failure().unavailable, ())
                self.assertEqual(ui.screenshot(), self.screenshot)
                with mock.patch.object(self, "screenshot", b"\xff\xd8\xffpixels"):
                    self.assertEqual(ui.screenshot(region=(0, 10, 800, 600), max_width=400, format="jpeg",
                                                   quality=80, cursor=True), self.screenshot)
                ui.click(0, 1)
                ui.right_click(1, 2, modifiers=["ctrl"])
                ui.middle_click(2, 3)
                ui.double_click(3, 4, modifiers=("cmd",))
                ui.click(65535, 0, button="left", count=3, modifiers=["shift", "alt"])
                ui.drag(0, 1, 2, 3)
                ui.drag(3, 4, 5, 6, duration_ms=50)
                ui.hold_key("Enter", 30000)
                ui.key_down("Shift")
                ui.mouse_down()
                ui.move(20, 40)
                ui.mouse_up()
                ui.key_up("Shift")
                ui.release_input()
                other.release_input()
                second = self.calls.pop()["session"]
                session = self.calls[0]["session"]
                self.assertEqual(uuid.UUID(session).version, 4)
                sessions.update([session, second])
                self.assertTrue(all(c.pop("session") == session for c in self.calls))
                self.assertEqual(self.calls, [
                    {"action": "tree"}, {"action": "tree"}, {"action": "position"}, {"action": "tree"},
                    {"action": "focus", "ref": "field-1"},
                    {"action": "setValue", "ref": "field-1", "value": ""},
                    {"action": "clickElement", "ref": "cancel"},
                    {"action": "clickElement", "name": "Cancel"},
                    {"action": "waitForElement", "name": "Cancel", "role": "button", "timeoutMs": 10000},
                    {"action": "smartClick", "name": "Cancel", "timeoutMs": 1},
                    {"action": "fill", "name": "Search", "role": "text field", "value": "vmpal", "timeoutMs": 30000},
                    {"action": "fill", "name": "Search", "value": "", "timeoutMs": 10000},
                    {"action": "waitForText", "text": "Ready", "timeoutMs": 10000},
                    {"action": "waitForText", "text": "Starting", "gone": True, "timeoutMs": 2500},
                    {"action": "waitForIdle", "timeoutMs": 10000},
                    {"action": "screenshot"}, {"action": "tree"},
                    {"action": "screenshot"},
                    {"action": "screenshot", "region": [0, 10, 800, 600], "maxWidth": 400,
                     "format": "jpeg", "quality": 80, "cursor": True},
                    {"action": "click", "x": 0, "y": 1},
                    {"action": "click", "x": 1, "y": 2, "button": "right", "modifiers": ["ctrl"]},
                    {"action": "click", "x": 2, "y": 3, "button": "middle"},
                    {"action": "click", "x": 3, "y": 4, "count": 2, "modifiers": ["cmd"]},
                    {"action": "click", "x": 65535, "y": 0, "count": 3, "modifiers": ["shift", "alt"]},
                    {"action": "drag", "fromX": 0, "fromY": 1, "toX": 2, "toY": 3, "durationMs": 500},
                    {"action": "drag", "fromX": 3, "fromY": 4, "toX": 5, "toY": 6, "durationMs": 50},
                    {"action": "holdKey", "key": "Enter", "durationMs": 30000},
                    {"action": "keyDown", "key": "Shift"}, {"action": "mouseDown"},
                    {"action": "move", "x": 20, "y": 40}, {"action": "mouseUp"},
                    {"action": "keyUp", "key": "Shift"}, {"action": "releaseInput"},
                ])
        self.assertEqual(len(sessions), 6)

    def test_click_and_screenshot_options_are_checked_before_sending(self):
        ui = Sandbox("vm_box").computer
        for kwargs in [
            {"region": []}, {"region": "1234"}, {"region": [0, 0, 5]}, {"region": [-1, 0, 1, 1]},
            {"region": [0, 0, 65536, 1]}, {"region": [0, 0, 1, 0]}, {"region": [5, 0, 1, 1]},
            {"region": [False, 0, 1, 1]}, {"region": [1.5, 0, 2, 1]}, {"max_width": 0}, {"max_width": 8193},
            {"format": "jpg"}, {"quality": 80}, {"format": "png", "quality": 80},
            {"format": "jpeg", "quality": 0}, {"format": "jpeg", "quality": 101}, {"cursor": 1},
        ]:
            with self.subTest(kwargs=kwargs), self.assertRaises(SandboxError):
                ui.screenshot(**kwargs)
        for kwargs in [
            {"button": "other"}, {"count": False}, {"count": 0}, {"count": 4}, {"count": 1.5},
            {"button": "right", "count": 2}, {"button": "middle", "count": 3},
            {"modifiers": ["shift", "shift"]}, {"modifiers": "cmd"}, {"modifiers": ["super"]},
        ]:
            with self.subTest(kwargs=kwargs), self.assertRaises(SandboxError):
                ui.click(1, 2, **kwargs)
        with self.assertRaises(SandboxError):
            ui.double_click(-1, 0)
        with self.assertRaises(SandboxError):
            ui.middle_click(0, 65536)
        self.assertEqual(self.server.requests, [])

    def test_click_is_never_replayed_and_screenshot_must_match_requested_format(self):
        ui = Sandbox("vm_box").computer
        with self.assertRaisesRegex(SandboxError, "dropped"):
            ui.double_click(99, 0)
        with self.assertRaisesRegex(SandboxError, "JPEG"):
            ui.screenshot(format="jpeg")
        self.screenshot = b"\xff\xd8\xffpixels"
        with self.assertRaisesRegex(SandboxError, "PNG"):
            ui.screenshot()
        self.assertEqual([c["action"] for c in self.calls], ["click", "screenshot", "screenshot"])
        self.assertEqual([s.ok for s in ui.capture_failure().steps], [False] * 3)

    def test_screenshot_size_limit(self):
        def oversized(request, route):
            request.body()
            request.send_response(200)
            request.send_header("Content-Length", str((64 << 20) + 1))
            request.end_headers()
            request.close_connection = True

        self.server.handle = oversized
        with self.assertRaisesRegex(SandboxError, "64 MiB"):
            Sandbox("vm_box").computer.screenshot()

    def test_find_uses_one_fresh_tree_and_returns_only_referenced_elements(self):
        ui = Sandbox("vm_box").computer
        self.assertEqual([e["ref"] for e in ui.find("Save", "BUTTON")], ["prompt", "shell"])
        self.assertEqual([e["ref"] for e in ui.find("save")], ["prompt", "field-1", "shell"])
        self.assertEqual(len(ui.find(role="button")), 4)
        self.assertEqual(len(ui.find()), 5)
        self.assertEqual(ui.find("sav"), [])
        self.tree = {"windows": [], "screen": TREE["screen"]}
        self.assertEqual(ui.find(), [])
        self.assertEqual(len(self.calls), 6)

    def test_find_combines_state_name_and_window_filters(self):
        ui = Sandbox("vm_box").computer
        self.assertEqual([e["ref"] for e in ui.find(contains="AV")], ["prompt", "field-1", "shell"])
        self.assertEqual([e["ref"] for e in ui.find("save", window_id="w1")], ["field-1"])
        self.assertEqual(ui.find(contains="av", window_id="W1"), [])
        self.assertEqual(ui.find(contains="av", window_id="w1", role="button"), [])
        self.assertEqual([e["ref"] for e in ui.find(contains="av", state="EDITABLE", role="TEXT FIELD",
                                                     window_id="w1")], ["field-1"])
        self.assertEqual(ui.find(state="edit"), [])
        self.tree = {"windows": [], "shell": [{"ref": "bad", "states": "editable"}]}
        self.assertEqual(ui.find(state="editable"), [])

    def test_smart_actions_do_not_repeat_lost_or_ambiguous_input(self):
        ui = Sandbox("vm_box").computer
        with self.assertRaisesRegex(SandboxError, "Ambiguous"):
            ui.smart_click("Save")
        with self.assertRaisesRegex(SandboxError, "dropped"):
            ui.smart_click("Lost")
        with self.assertRaisesRegex(SandboxError, "dropped"):
            ui.fill("Lost", "private-value")
        self.assertEqual([c["action"] for c in self.calls], ["smartClick", "smartClick", "fill"])

    def test_wait_for_element_requires_a_valid_reply(self):
        ui = Sandbox("vm_box").computer
        for reply in [None, [], b"{", b"\xff", {"ok": True}, {"ok": 1, "element": {"ref": "id", "role": "button"}},
                      {"ok": True, "element": []}, {"ok": True, "element": {"ref": " ", "role": "button"}},
                      {"ok": True, "element": {"ref": "id", "role": 5}}, {"ok": True, "element": {"ref": "id"}}]:
            self.wait_reply = reply
            with self.subTest(reply=reply), self.assertRaises(SandboxError):
                ui.wait_for_element("Cancel")

    def test_smart_options_are_validated_before_sending(self):
        ui = Sandbox("vm_box").computer
        for method, args, kwargs in [
            (ui.smart_click, ("",), {}), (ui.wait_for_element, (None,), {}),
            (ui.fill, ("Email", "x"), {"role": " "}), (ui.wait_for_element, ("x",), {"role": "é" * 2049}),
            (ui.smart_click, ("é" * 2049,), {}), (ui.wait_for_element, ("x",), {"timeout_ms": False}),
            (ui.smart_click, ("x",), {"timeout_ms": 30001}), (ui.fill, ("x", ""), {"timeout_ms": 0}),
            (ui.wait_for_idle, (), {"timeout_ms": 1.5}), (ui.wait_for_text, ("x",), {"timeout_ms": 0}),
            (ui.wait_for_text, ("x",), {"gone": 1}), (ui.wait_for_text, ("x",), {"gone": None}),
            (ui.wait_for_text, (" ",), {}), (ui.wait_for_text, ("x" * 201,), {}),
            (ui.find, (), {"state": ""}), (ui.find, (), {"window_id": 1}), (ui.find, (), {"contains": " "}),
        ]:
            with self.subTest(method=method, kwargs=kwargs), self.assertRaises(SandboxError):
                method(*args, **kwargs)
        for value in (None, "one\ntwo", "a\tb", "a\u2028b", "\0", "\u200d", "\udfff"):
            with self.subTest(value=value), self.assertRaises(SandboxError):
                ui.fill("Search", value)
        for value in ("a" * 160, "🚀" * 80):
            with self.assertRaisesRegex(SandboxError, "set_value"):
                ui.fill("Search", value)
        self.assertEqual(self.server.requests, [])
        ui.fill("é" * 2048, "🚀" * 79 + "x")
        ui.wait_for_text("🚀" * 200)
        ui.set_value("field-1", "a" * 160)
        self.assertEqual([c["action"] for c in self.calls], ["fill", "waitForText", "setValue"])

    def test_capture_failure_is_private_and_does_not_send_the_result(self):
        ui = Sandbox("vm_box").computer
        result = Result(7, "private-out", "private-error", "failed")
        self.tree = {**TREE, "value": "private-tree"}
        capture = ui.capture_failure(result)
        self.assertIsInstance(capture, FailureDiagnostics)
        self.assertIs(capture.captured_at.tzinfo, timezone.utc)
        self.assertEqual(capture.screenshot, self.screenshot)
        self.assertEqual(capture.tree, self.tree)
        self.assertIs(capture.result, result)
        self.assertEqual(capture.unavailable, ())
        self.assertEqual(capture.steps, ())
        self.assertNotIn("private", repr(capture))
        self.assertNotIn("private", str(capture))
        self.assertEqual([c["action"] for c in self.calls], ["screenshot", "tree"])
        self.assertTrue(all(c.keys() == {"action", "session"} for c in self.calls))

    def test_capture_failure_returns_whatever_is_available(self):
        ui = Sandbox("vm_box").computer
        with mock.patch.object(self, "screenshot", None):
            capture = ui.capture_failure()
            self.assertEqual(capture.unavailable, ("screenshot",))
            self.assertIsNone(capture.screenshot)
            self.assertIsNone(capture.result)
            self.assertEqual(capture.tree, TREE)
            self.assertNotIn("private", repr(capture))
        self.tree = []
        capture = ui.capture_failure()
        self.assertEqual(capture.unavailable, ("tree",))
        self.assertIsNone(capture.tree)
        self.assertEqual(capture.screenshot, self.screenshot)
        self.screenshot = b"invalid"
        self.assertEqual(ui.capture_failure().unavailable, ("screenshot", "tree"))

    def test_capture_steps_are_sanitized_and_include_failed_requests(self):
        ui = Sandbox("vm_box").computer
        with mock.patch("vmpal._computer.monotonic_ns", side_effect=[300, 17_999_999]):
            ui.fill("private-label", "private-input")
        ui.click_element("private-ref")
        ui.type("private-text")
        ui.click(4096, 1234)
        with self.assertRaises(SandboxError):
            ui.smart_click("Save")
        with self.assertRaises(SandboxError):
            ui.smart_click("Lost")
        with self.assertRaises(SandboxError):
            ui.focus("stale")
        self.wait_reply = {"ok": True, "element": {"role": "button"}}
        with self.assertRaises(SandboxError):
            ui.wait_for_element("private-selector")
        self.screenshot = b"invalid"
        with self.assertRaises(SandboxError):
            ui.screenshot()
        with self.assertRaises(SandboxError):
            ui.smart_click("")  # Rejected locally. There was no desktop request.
        expected = [("fill", True), ("clickElement", True), ("type", True), ("click", True),
                    ("smartClick", False), ("smartClick", False), ("focus", False),
                    ("waitForElement", False), ("screenshot", False)]
        capture = ui.capture_failure()
        self.assertEqual([(s.action, s.ok) for s in capture.steps], expected)
        self.assertEqual(capture.steps[0], DesktopStep("fill", 17, True))
        self.assertTrue(all(type(s.elapsed_ms) is int and s.elapsed_ms >= 0 for s in capture.steps))
        self.assertEqual([c["action"] for c in self.calls], [a for a, _ in expected] + ["screenshot", "tree"])
        for value in ("private", "vm_box", self.calls[0]["session"], "Ambiguous", "Save", "Lost", "stale"):
            self.assertNotIn(value, repr(capture))

    def test_capture_steps_are_bounded_immutable_and_per_handle(self):
        ui, other = Sandbox("vm_box").computer, Sandbox("vm_box").computer
        ui.release_input()
        ui.click(4, 6)
        ui.press("Enter")
        for _ in range(31):
            ui.position()
        other.tree()
        first = ui.capture_failure()
        self.assertEqual([s.action for s in first.steps], ["press"] + ["position"] * 31)
        self.assertEqual([s.action for s in other.capture_failure().steps], ["tree"])
        self.assertEqual(ui.capture_failure().steps, first.steps)
        ui.wait_for_idle()
        self.assertEqual([s.action for s in ui.capture_failure().steps], ["position"] * 31 + ["waitForIdle"])
        self.assertEqual(first.steps[0].action, "press")
        self.assertEqual(len(self.calls), 34 + 1 + 4 * 2 + 1)

    def test_errors_never_replay_input_or_guess_an_element(self):
        ui = Sandbox("vm_box").computer
        with self.assertRaisesRegex(SandboxError, "Ambiguous"):
            ui.click_text("Save")
        with self.assertRaisesRegex(SandboxError, "could not apply"):
            ui.focus("stale")
        with self.assertRaises(SandboxError):
            ui.key_down("Lost")
        self.assertEqual([c["action"] for c in self.calls], ["clickElement", "focus", "keyDown"])
        self.position = {"x": True, "y": 5}
        self.tree = {"screen": {"width": 1}, "windows": {}}
        for method in (ui.position, ui.display, ui.windows):
            with self.assertRaises(SandboxError):
                method()
        self.tree = {"windows": [], "shell": {}}
        with self.assertRaisesRegex(SandboxError, "element list"):
            ui.find()

    def test_invalid_input_rejected_before_sending(self):
        ui = Sandbox("vm_box").computer
        for method, args in [
            (Sandbox("linux").computer.mouse_down, ()), (ui.drag, (1, 2, 3, 4, 49)), (ui.drag, (1, 2, 3, 4, 5001)),
            (ui.drag, (0, 1, -1, 2)), (ui.hold_key, ("a", 0)), (ui.hold_key, ("a", 30001)),
            (ui.hold_key, ("a", True)), (ui.hold_key, ("a", 1.5)), (ui.click_text, (" ",)), (ui.focus, ("",)),
            (ui.set_value, ("id", None)), (ui.key_up, ("",)),
        ]:
            with self.subTest(method=method, args=args), self.assertRaises(SandboxError):
                method(*args)
        self.assertEqual(self.server.requests, [])
