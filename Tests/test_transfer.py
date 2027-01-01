"""File transfer checks against disposable loopback and native endpoints."""

import io
import json
import tarfile
import threading
import unittest
from concurrent.futures import CancelledError
from contextlib import ExitStack
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import SandboxClient, SandboxError
from vmpal._client import CHUNK


class TransferTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = stack.enter_context(scratch())
        self.server = Server(self.base, self.handle)
        stack.callback(self.server.stop)
        url = self.server.asked()[1]["url"].removesuffix("/v1")
        self.keyed = SandboxClient(url=url + "/v1/sandbox", api_key=self.server.key).connect("box").files
        self.native = SandboxClient(socket=self.server.path).connect("box").files
        self.source = self.base / "source"
        self.source.mkdir()
        self.file = self.source / "payload"
        self.data = b"abc" * CHUNK + b"!"
        self.file.write_bytes(self.data)
        self.target = self.base / "destination"
        self.cleaned = []
        self.payload = None

    def archive(self, directory):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            item = tarfile.TarInfo("folder/payload" if directory else "payload")
            item.size = len(self.data)
            tar.addfile(item, io.BytesIO(self.data))
        return buffer.getvalue()

    def handle(self, request, route):
        route = route.replace(" /sandbox/", " /", 1)
        path = parse_qs(urlsplit(request.path).query).get("path", [""])[0]
        if route == "GET /sandboxes/box":
            return 200, {"id": "box", "status": "running", "state": "ready"}
        if route == "GET /toolbox/box/files/info":
            return 200, {"isDir": path.endswith("/folder")}
        if route == "GET /toolbox/box/files/download":
            return 200, self.archive(True) if path.endswith(".tar") else self.data
        if route == "GET /sandboxes/box/archive":
            return 200, self.archive(path == "folder")
        if route == "POST /toolbox/box/files/upload":
            raw = request.body()
            self.payload = raw.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
            return 200, {}
        if route == "PUT /sandboxes/box/archive":
            self.payload = request.body()
            return 200, {}
        if route == "POST /toolbox/box/processes":
            command = json.loads(request.body())["argv"]
            if command[0] == "tar":
                return 201, {"id": "p", "state": "terminal", "exitCode": 0, "logs": {"eof": True}}
        if route == "DELETE /toolbox/box/files":
            self.cleaned.append(path)
            return 204, b""
        if route in ("POST /toolbox/box/files/permissions", "POST /toolbox/box/files/folder"):
            return 200, {}
        return 400, {"message": "Unexpected request."}

    def assert_progress(self, progress, size):
        self.assertGreater(len(progress), 1)
        self.assertEqual(progress, sorted(set(progress)))
        self.assertGreater(progress[0], 0)
        self.assertEqual(progress[-1], size)

    def test_upload_progress_counts_payload_and_archive_bytes(self):
        for files in (self.keyed, self.native):
            for source in (self.source, self.file):
                progress = []
                files.upload(source, on_progress=progress.append)
                self.assert_progress(progress, len(self.payload))
                if files is self.keyed and source == self.file:
                    self.assertEqual(self.payload, self.data)
                else:
                    with tarfile.open(fileobj=io.BytesIO(self.payload)) as tar:
                        self.assertEqual(tar.extractfile("payload").read(), self.data)
        self.assertEqual(len(self.cleaned), 1)

    def test_download_progress_and_merge(self):
        for files in (self.keyed, self.native):
            for directory in (True, False):
                progress = []
                target = self.base / ("folder" if directory else "payload")
                files.download(target.name, target, on_progress=progress.append)
                size = len(self.data) if files is self.keyed and not directory else len(self.archive(directory))
                self.assert_progress(progress, size)
                self.assertEqual(((target / "payload") if directory else target).read_bytes(), self.data)
        self.assertEqual(len(self.cleaned), 1)

    def test_zero_length_files_report_zero(self):
        self.data = b""
        self.file.write_bytes(b"")
        progress = []
        self.keyed.upload(self.file, on_progress=progress.append)
        self.keyed.download("payload", self.target, on_progress=progress.append)
        self.assertEqual(progress, [0, 0])
        self.assertEqual(self.target.read_bytes(), b"")

    def test_pre_cancel_and_invalid_callbacks_do_no_io(self):
        requests = list(self.server.requests)
        for files in (self.keyed, self.native):
            for method, args in [(files.upload, [self.file]), (files.download, ["payload", self.target])]:
                with self.assertRaises(CancelledError):
                    method(*args, cancel=lambda: True)
                for invalid in [dict(on_progress=3), dict(cancel=True)]:
                    with self.assertRaises(SandboxError):
                        method(*args, **invalid)
        self.assertEqual(self.server.requests, requests)
        self.assertFalse(self.target.exists())

    def test_cancel_after_first_chunk_discards_partial_data_and_remote_scratch(self):
        self.target.mkdir()
        original = self.target / "payload"
        original.write_bytes(b"untouched")
        for files in (self.keyed, self.native):
            for method, args in [(files.upload, [self.file]), (files.upload, [self.source]),
                                 (files.download, ["payload", original]), (files.download, ["folder", self.target])]:
                progress = []
                with self.assertRaises(CancelledError):
                    method(*args, on_progress=progress.append, cancel=lambda: bool(progress))
                self.assertEqual(len(progress), 1)
                self.assertLess(progress[0], len(self.data))
                self.assertEqual(original.read_bytes(), b"untouched")
                self.assertFalse(list(self.base.rglob(".vmpal-copy-*")))
        self.assertEqual(len(self.cleaned), 2)
        self.assertTrue(all(path.startswith("/tmp/.vmpal-") for path in self.cleaned))
        self.assertFalse(any(route.endswith(("/permissions", "/folder")) for route in self.server.requests))

    def test_cancel_during_remote_archive_creation_interrupts_tar(self):
        cancelled = threading.Event()
        signals = []

        def handle(request, route):
            if route.endswith("/processes"):
                request.body()
                cancelled.set()
                return 201, {"id": "pack", "state": "running"}
            if route.endswith("/processes/pack/signals"):
                signals.append(json.loads(request.body())["signal"])
                return 200, {}
            return self.handle(request, route)

        self.server.handle = handle
        with self.assertRaises(CancelledError):
            self.keyed.download("folder", self.target, cancel=cancelled.is_set)
        self.assertEqual(signals, ["SIGTERM"])
        self.assertEqual(len(self.cleaned), 1)
        self.assertFalse(self.target.exists())

    def test_callback_failures_abort_download_and_archive_upload(self):
        self.target.write_text("prior data")
        for method, args in [(self.keyed.download, ["payload", self.target]), (self.native.upload, [self.source])]:
            calls = []

            def fail(count):
                calls.append(count)
                raise ValueError("stop")

            with self.assertRaisesRegex(ValueError, "stop"):
                method(*args, on_progress=fail)
            self.assertEqual(len(calls), 1)
        self.assertEqual(self.target.read_text(), "prior data")

    def test_progress_is_live_and_truncated_download_keeps_destination(self):
        gate = threading.Event()
        first = b"first"
        self.target.write_text("original")

        def handle(request, route):
            if route.endswith("/files/download"):
                request.send_response(200)
                request.send_header("Content-Length", str(len(self.data)))
                request.end_headers()
                request.wfile.write(first)
                if gate.wait(2):
                    request.wfile.write(b"incomplete")
                request.close_connection = True
                return None
            return self.handle(request, route)

        self.server.handle = handle
        progress = []

        def received(count):
            progress.append(count)
            gate.set()

        with self.assertRaisesRegex(SandboxError, "dropped"):
            self.keyed.download("payload", self.target, on_progress=received)
        self.assertEqual(progress, [len(first), len(first + b"incomplete")])
        self.assertEqual(self.target.read_text(), "original")
        self.assertFalse(list(self.base.glob(".vmpal-copy-*")))


if __name__ == "__main__":
    unittest.main()
