"""Automatic recording with a synthetic desktop. No user credentials or VM."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from vmpal import Computer, SandboxError


KEY = "vmpal_sk_should_not_be_saved"
VIDEO = b"\x00\x00\x00\x18ftypmp42\x00\xff"
PNG = b"\x89PNG\r\n\x1a\npixels"
ACTIVE = dict(id="6690282d-ca8d-49aa-a0ea-b07855c419bb", state="recording", startedAt="2026-01-01T01:02:03Z",
              durationMs=0, bytes=0, fps=6)
READY = dict(ACTIVE, state="ready", durationMs=700, bytes=len(VIDEO), error=KEY)


class FailureRecordingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.calls = []
        self.errors = set()
        self.ui = Computer("vm_box", _client=SimpleNamespace(call=self.call))

    def call(self, method, path, *, body=None, **kwargs):
        action = ("delete" if method == "DELETE" else (body or {}).get("action") or path.split("/")[-1])
        self.calls.append(action)
        if action in self.errors:
            raise SandboxError(KEY)
        if action == "start":
            self.start = body
            return ACTIVE
        if action == "stop":
            return READY
        if action == "download":
            return VIDEO
        if action == "screenshot":
            return PNG
        if action == "tree":
            return {"screen": {"width": 720, "height": 480}, KEY: KEY, "windows": [{"title": KEY, "elements": [
                {"role": "button", "name": KEY, "value": KEY, "x": 2}, {"role": KEY, "text": KEY}]}]}
        self.assertIn(action, ["delete", "type"])
        return {"ok": True}

    def test_success_discards_without_diagnostics(self):
        with self.ui.record_on_failure(self.root, fps=6, max_seconds=30, cursor=False):
            self.ui.type(KEY)
        self.assertEqual(self.start, {"fps": 6, "maxSeconds": 30, "cursor": False})
        self.assertEqual(self.calls, ["start", "type", "stop", "delete"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_private_unique_artifacts_and_original_failure(self):
        problem = AssertionError(KEY)
        for include in (False, True):
            with self.assertRaises(AssertionError) as caught:
                with self.ui.record_on_failure(self.root, include_tree=include):
                    self.ui.type(KEY)
                    raise problem
            self.assertIs(caught.exception, problem)
        self.assertEqual(self.calls.count("delete"), 2)
        folders = list(self.root.iterdir())
        self.assertEqual(len(folders), 2)
        self.assertEqual(len(list(self.root.glob("*/tree.json"))), 1)
        for folder in folders:
            self.assertTrue(folder.name.startswith("vmpal-failure-"))
            self.assertEqual((folder / "screenshot.png").read_bytes(), PNG)
            self.assertEqual((folder / "recording.mp4").read_bytes(), VIDEO)
            for file in folder.glob("*.json"):
                self.assertNotIn(KEY, file.read_text())
            report = json.loads((folder / "diagnostics.json").read_text())
            self.assertEqual(report["steps"][-1]["action"], "type")
            self.assertEqual(report["unavailable"], [])
            if os.name == "posix":
                self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
                for file in folder.iterdir():
                    self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        tree = json.loads(next(self.root.glob("*/tree.json")).read_text())
        self.assertEqual(tree["windows"][0]["elements"][0], {"role": "button", "x": 2})

    def test_no_cleanup_error_masks_failure(self):
        self.errors.update(["stop", "delete", "tree"])
        problem = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt) as caught:
            with self.ui.record_on_failure(self.root):
                raise problem
        self.assertIs(caught.exception, problem)
        self.assertEqual(self.calls, ["start", "stop", "stop", "screenshot", "tree", "delete"])
        report = json.loads(next(self.root.glob("*/diagnostics.json")).read_text())
        self.assertEqual(report["unavailable"], ["tree", "recording"])
        self.assertEqual(next(self.root.glob("*/screenshot.png")).read_bytes(), PNG)

    def test_invalid_directory_or_option_rejected_before_start(self):
        for directory, include in [("", True), (self.root / "missing", False), (self.root, 1)]:
            with self.assertRaises(SandboxError):
                with self.ui.record_on_failure(directory, include_tree=include):
                    self.fail("entered block")
        self.assertEqual(self.calls, [])

    def test_discard_error_after_success_is_visible(self):
        self.errors.add("delete")
        with self.assertRaisesRegex(SandboxError, "discard") as caught:
            with self.ui.record_on_failure(self.root):
                pass
        self.assertNotIn(KEY, str(caught.exception))
