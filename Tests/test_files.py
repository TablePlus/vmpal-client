"""Run with PYTHONPATH=Python/src python3 Tests/test_files.py."""

import json
import threading
import unittest
from contextlib import ExitStack
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import Sandbox, SandboxError
from vmpal._client import Client
from vmpal._files import FileEvent, FileInfo, FileMatch, WrittenFile


class FileTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.server = Server(resources.enter_context(scratch()), self.handle, key="fake-files-client")
        resources.callback(self.server.stop)
        url = self.server.asked()[1]["url"].removesuffix("/v1")
        self.client = Client("", (url + "/v1/sandbox", self.server.key, True))
        self.files = Sandbox("box", _bound=self.client).files
        self.local = Sandbox("box", _bound=Client("", (url, self.server.key, True))).files
        self.calls = []
        self.disconnected = threading.Event()
        self.binary = b"\x00\xff\r\n--test-here\r\n"
        self.multipart = (
            b'--test\r\nContent-Disposition: form-data; name="file"; filename="/workspace/a/_"; '
            b"filename*=UTF-8''%2Fworkspace%2Fa%2F%C3%A9\r\nContent-Type: application/octet-stream\r\n\r\n" + self.binary +
            b'\r\n--test\r\nContent-Disposition: form-data; name="error"; filename="/workspace/b/_"; '
            b"filename*=UTF-8''%2Fworkspace%2Fb%2F%C3%A9\r\nContent-Type: application/json\r\n\r\n" +
            json.dumps({"path": "/workspace/b/é", "message": "not found"}).encode() + b"\r\n--test--\r\n"
        )

    def handle(self, request, call):
        query = {k: values[0] for k, values in parse_qs(urlsplit(request.path).query).items()}
        path = query.get("path")
        body = request.body()
        self.calls.append((call, query, body, request.headers["Content-Type"]))
        call = call.replace(" /sandbox/", " /", 1)
        metadata = {"path": "/workspace/test file", "name": "test file", "size": 3, "isDir": False, "mode": "-rw-r--r--",
                    "permissions": "0644", "owner": "1000", "group": "1000", "modTime": "then", "modifiedAt": "now"}
        if path == "/workspace/denied":
            return 403, {"message": "access denied to " + self.server.key}
        if call == "GET /toolbox/box/files":
            return 200, [metadata]
        if call == "GET /toolbox/box/files/info":
            return 200, metadata
        if call == "GET /toolbox/box/files/search":
            return 200, {"files": ["/workspace/n.py"], "skipped": []}
        if call == "GET /toolbox/box/files/find":
            return 200, {"items": [{"file": "/workspace/n.py", "line": 3, "content": "a+b & c"}], "skipped": ["x"]}
        if call == "POST /toolbox/box/files/folder":
            return 201, b""
        if call == "POST /toolbox/box/files/move":
            return 200, b""
        if call == "DELETE /toolbox/box/files":
            return 204, b""
        if call == "POST /toolbox/box/files/bulk-upload":
            return 200, {"files": [{"path": "/workspace/a/é", "bytes": len(self.binary)}], "errors": ["b failed"]}
        if call == "POST /toolbox/box/files/bulk-download":
            request.send_response(200)
            request.send_header("Content-Type", 'multipart/form-data; boundary="test"')
            request.send_header("Content-Length", str(len(self.multipart)))
            request.end_headers()
            request.wfile.write(self.multipart)
            return None
        if call == "GET /toolbox/box/files/watch":
            request.send_response(200)
            request.send_header("Content-Type", "text/event-stream; charset=utf-8")
            request.send_header("Transfer-Encoding", "chunked")
            request.end_headers()

            def chunk(data):
                request.wfile.write(b"%x\r\n%b\r\n" % (len(data), data))

            chunk(b"event: start\ndata: {}\n\n: heartbeat\n\n")
            if path == "/workspace/bad":
                chunk(b"event: fs\ndata: broken\n\n")
                return None
            if path == "/workspace/disconnect":
                return None
            if path != "/workspace/idle":
                chunk(b'event: fs\r\ndata: {"name":"dir/\xc3')
                chunk(b'\xa9","type":"write","isDir":false,"timestamp":123}\r\n\r\n')
                chunk(b"event: overflow\ndata: {\"dropped\":true}\n\n")
            request.connection.settimeout(3)
            if not request.connection.recv(1):
                self.disconnected.set()
            return None
        return 400, {"message": "unexpected request"}

    def test_listing_search_and_changes(self):
        entry = self.files.stat("test file")
        self.assertIsInstance(entry, FileInfo)
        self.assertEqual((entry.modified_at, entry.is_dir, entry.permissions), ("now", False, "0644"))
        self.assertEqual(self.local.list("test file", depth=2), [entry])
        self.assertEqual(self.calls[-1][1], {"depth": "2", "path": "/workspace/test file"})
        self.assertEqual(self.server.requests[:2], ["GET /v1/sandbox/toolbox/box/files/info", "GET /toolbox/box/files"])
        self.assertEqual(self.files.glob(".", "*.py").files, ["/workspace/n.py"])
        self.assertEqual(self.calls[-1][1]["pattern"], "*.py")
        found = self.files.grep(".", "a+b & c")
        self.assertEqual(found.items, [FileMatch("/workspace/n.py", 3, "a+b & c")])
        self.assertEqual(found.skipped, ["x"])
        self.assertEqual(self.calls[-1][1]["pattern"], "a+b & c")
        self.files.mkdir("dir")
        self.files.move("dir", "/tmp/new")
        self.assertEqual(self.calls[-1][1], {"source": "/workspace/dir", "destination": "/tmp/new"})
        self.files.remove("/tmp/new", recursive=True)
        self.assertEqual(self.calls[-1][1], {"path": "/tmp/new", "recursive": "true"})

    def test_multipart_roundtrip_and_individual_errors(self):
        written = self.files.write_many({"a/é": self.binary, "b/é": "other"})
        self.assertEqual(written.files, [WrittenFile("/workspace/a/é", len(self.binary))])
        self.assertEqual(written.errors, ["b failed"])
        _, query, raw, media_type = self.calls[-1]
        self.assertEqual(query, {"atomic": "true"})
        self.assertIn("multipart/form-data; boundary=", media_type)
        self.assertIn('name="files[0].path"\r\n\r\n/workspace/a/é\r\n'.encode(), raw)
        self.assertIn(b'name="files[1].file"; filename="upload"', raw)
        self.assertIn(self.binary, raw)
        result = self.files.read_many(["a/é", "b/é"])
        self.assertEqual(json.loads(self.calls[-1][2]), {"paths": ["/workspace/a/é", "/workspace/b/é"]})
        self.assertEqual(result.files, {"/workspace/a/é": self.binary})
        self.assertEqual(result.errors, {"/workspace/b/é": "not found"})

    def test_boundaries_and_rejections(self):
        self.assertRaises(SandboxError, self.files.stat, "../other")
        self.assertRaises(SandboxError, self.files.remove, "//", recursive=True)
        self.assertRaises(SandboxError, self.files.move, "ok", "/")
        self.assertRaises(SandboxError, self.files.list, ".", depth=0)
        self.assertRaises(SandboxError, self.files.read_many, ["x", "/workspace/x"])
        self.assertRaises(SandboxError, self.files.write_many, {"a": b"x" * ((16 << 20) + 1)})
        self.assertRaises(SandboxError, self.files.write_many, {"bad\nname": "x"})
        self.assertRaises(SandboxError, self.files.read_many, ["x"] * 129)
        for box in (Sandbox("vm_box", _bound=self.client), Sandbox("box", _bound=Client("/unused"))):
            self.assertRaisesRegex(SandboxError, "Linux image", box.files.list, ".")
        self.assertFalse(self.calls)
        with self.assertRaises(SandboxError) as error:
            self.files.stat("denied")
        self.assertEqual(error.exception.status, 403)
        self.assertNotIn(self.server.key, str(error.exception))
        self.multipart = b"--test--\r\n"
        self.assertRaisesRegex(SandboxError, "Incomplete", self.files.read_many, ["x"])

    def test_watch_stream(self):
        changes = []
        ready = threading.Event()

        def handle(event):
            changes.append(event)
            if event.dropped:
                ready.set()

        with self.files.watch_dir(".", handle, recursive=True) as watcher:
            self.assertTrue(ready.wait(2))
            watcher.stop()
            watcher.wait_for_exit(2)
        self.assertEqual(changes, [FileEvent("write", "dir/é", False, 123), FileEvent("overflow", dropped=True)])
        self.assertEqual(self.calls[-1][1], {"path": "/workspace", "recursive": "true"})
        self.assertTrue(self.disconnected.wait(1))

    def test_idle_shutdown(self):
        watch = self.files.watch_dir("idle", self.fail)
        self.assertRaises(TimeoutError, watch.wait_for_exit, 0.02)
        watch.stop()
        watch.stop()
        watch.wait_for_exit(2)
        self.assertTrue(self.disconnected.wait(1))

    def test_watch_failure(self):
        for path in ("bad", "disconnect"):
            watch = self.files.watch_dir(path, self.fail)
            self.assertRaises(SandboxError, watch.wait_for_exit, 2)
        def fail(_):
            raise ValueError("failed callback")
        watch = self.local.watch_dir(".", fail)
        self.assertRaisesRegex(ValueError, "failed callback", watch.wait_for_exit, 2)


if __name__ == "__main__":
    unittest.main()
