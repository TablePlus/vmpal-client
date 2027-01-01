"""VM clone video recordings through native discovery, local Settings and Fleet."""

import contextlib
import json
import os
import unittest
from unittest import mock

from libraries import Server, scratch
from vmpal import Computer, Recording, Sandbox, SandboxError
from vmpal._client import _ENV_PAIRS


ID = "6690282d-ca8d-49aa-a0ea-b07855c419bb"
VIDEO = b"\x00\x00\x00\x18ftypmp42\x00\xff"
ACTIVE = dict(id=ID, state="recording", startedAt="2026-01-01T01:02:03Z", durationMs=0, bytes=0, fps=4)
READY = dict(ACTIVE, state="ready", durationMs=700, bytes=len(VIDEO))


class RecordingsTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {k: "" for pair in _ENV_PAIRS for k in pair}))
        self.server = Server(stack.enter_context(scratch()), self.handle)
        stack.callback(self.server.stop)
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.server.path
        self.prefix = "/v1"
        self.starts = []
        self.mode = "recording"

    def handle(self, request, _route):
        base = self.prefix + "/sandboxes/vm_box"
        if request.command == "GET" and request.path == base:
            return 200, {"id": "vm_box", "class": "vm", "state": "ready"}
        path = request.path.removeprefix(base + "/recordings")
        if request.command == "POST" and path == "/start":
            self.starts.append(json.loads(request.body()))
            if self.mode == "lost":
                request.close_connection = True
                return None
            return 200, ACTIVE
        if request.command == "GET" and path == "":
            return 200, {"recordings": [ACTIVE]}
        if request.command == "GET" and path == "/" + ID:
            return 200, (dict(ACTIVE, id="0" + ID[1:]) if self.mode == "bad-id" else ACTIVE)
        if request.command == "POST" and path == "/" + ID + "/stop" and json.loads(request.body()) == {}:
            self.mode = "ready"
            return 200, READY
        if request.command == "GET" and path == "/" + ID + "/download":
            if self.mode == "recording":
                return 409, {"message": "still recording"}
            body = VIDEO if self.mode != "invalid" else b"bogus"
            request.send_response(200)
            request.send_header("Content-Type", "video/mp4")
            request.send_header("Content-Length", str((32 << 20) + 1 if self.mode == "oversized" else len(body)))
            request.end_headers()
            request.wfile.write(body)
            return None
        if request.command == "DELETE" and path == "/" + ID:
            return 200, {"ok": True}
        return 404, {}

    def test_recordings_on_each_endpoint(self):
        for prefix in ("/v1", "", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                self.prefix = prefix
                if prefix != "/v1":
                    url = self.server.asked()[1]["url"].removesuffix("/v1")
                    os.environ.update(VMPAL_V1_API_URL=url + prefix, VMPAL_API_KEY=self.server.key)
                self.mode = "recording"
                self.starts.clear()
                recordings = Sandbox.connect("vm_box").computer.recordings
                clip = recordings.start(fps=4, max_seconds=30, cursor=False)
                self.assertEqual(self.starts, [dict(fps=4, maxSeconds=30, cursor=False)])
                self.assertEqual(clip, Recording(ID, "recording", ACTIVE["startedAt"], 0, 0, 4))
                self.assertEqual(recordings.list(), [clip])
                self.assertEqual(recordings.get(ID), clip)
                with self.assertRaises(SandboxError) as active:
                    recordings.download(ID)
                self.assertEqual(active.exception.status, 409)
                ready = recordings.stop(ID)
                self.assertEqual(ready.duration_ms, 700)
                self.assertEqual(ready, recordings.stop(ID))
                self.assertEqual(recordings.download(ID), VIDEO)
                recordings.delete(ID)

    def test_reject_invalid_inputs_and_responses(self):
        recordings = Computer("vm_box").recordings
        with self.assertRaisesRegex(SandboxError, "VM clone"):
            Computer("linux").recordings.list()
        for options in (dict(fps=True), dict(fps=13), dict(max_seconds=0), dict(max_seconds=601), dict(cursor=1)):
            with self.assertRaises(SandboxError):
                recordings.start(**options)
        with self.assertRaises(SandboxError):
            recordings.delete("../id")
        self.assertEqual(self.server.requests, [])
        self.mode = "bad-id"
        with self.assertRaisesRegex(SandboxError, "response"):
            recordings.get(ID)
        for mode, message in (("invalid", "MP4"), ("oversized", "32 MiB")):
            self.mode = mode
            with self.assertRaisesRegex(SandboxError, message):
                recordings.download(ID)
        self.mode = "lost"
        with self.assertRaises(SandboxError):
            recordings.start()
        self.assertEqual(self.starts, [dict(fps=5, maxSeconds=600, cursor=True)])
