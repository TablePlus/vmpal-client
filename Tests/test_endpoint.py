"""Run with PYTHONPATH=Python/src python3 Tests/test_endpoint.py."""

import contextlib
import http.client
import io
import os
import socket
import tarfile
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import Sandbox, SandboxError
from vmpal._client import Client, _ENV_PAIRS
from vmpal._sandbox import _Hold


class NativeHoldTests(unittest.TestCase):
    def setUp(self):
        self.hold = _Hold("/sandboxes/box/hold", Client(""))
        self.local, self.remote = socket.socketpair()
        for sock in (self.local, self.remote):
            self.addCleanup(sock.close)
        self.remote.settimeout(2)
        self.connection = http.client.HTTPConnection("localhost")
        self.connection.sock = self.local
        self.addCleanup(self.connection.close)
        self.connection.request("GET", "/hold", headers={"Connection": "close"})
        self.remote.recv(4096)
        self.remote.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nTransfer-Encoding: chunked\r\n\r\n")

    def test_close_unblocks_detached_hold_stream(self):
        reading = threading.Event()

        def open_hold(*args, opened):
            opened(self.connection)
            response = self.connection.getresponse()
            reading.set()
            return self.connection, response

        with mock.patch.object(Client, "open", side_effect=open_hold):
            self.hold.start()
            try:
                self.assertTrue(reading.wait(2))
                self.assertIsNone(self.connection.sock)
                self.hold.close()
                self.assertEqual(self.remote.recv(1), b"")
            finally:
                self.hold.close()
                self.remote.close()
                self.hold.join(2)
        self.assertFalse(self.hold.is_alive())

    @unittest.skipUnless(hasattr(os, "register_at_fork"), "Requires fork support")
    def test_child_forgets_only_its_copy_of_the_hold(self):
        # Duplicate the descriptor as fork would, without forking a threaded test runner.
        with self.local.dup() as parent:
            self.hold._keep(self.connection)
            with self.connection.getresponse():
                self.assertIsNone(self.connection.sock)
                self.hold.forget()
                self.assertEqual(self.local.fileno(), -1)
                self.remote.sendall(b"heartbeat")
                self.assertEqual(parent.recv(9), b"heartbeat")


class EndpointTests(unittest.TestCase):
    def setUp(self):
        resources = contextlib.ExitStack()
        self.addCleanup(resources.close)
        resources.enter_context(mock.patch.dict(os.environ, {name: "" for pair in _ENV_PAIRS for name in pair}))
        self.folder = resources.enter_context(scratch())
        self.a = Server(self.folder, self.handle, key="fake-secret-for-a")
        resources.callback(self.a.stop)
        self.b = Server(resources.enter_context(scratch()), self.handle, key="fake-secret-for-b")
        resources.callback(self.b.stop)
        self.archives = []
        self.uploads = []

    @staticmethod
    def use(server, prefix=""):
        url = server.asked()[1]["url"].removesuffix("/v1") + prefix
        os.environ.update(VMPAL_V1_API_URL=url, VMPAL_API_KEY=server.key)
        return url

    def handle(self, request, call):
        data = request.body()
        path = parse_qs(urlsplit(request.path).query).get("path", [""])[0]
        call = call.replace(" /sandbox/", " /", 1)
        if call == "POST /sandboxes":
            return 202, {"id": "box", "status": "running", "state": "ready"}
        if call == "GET /sandboxes/box":
            return 200, {"id": "box", "status": "running", "state": "ready"}
        if call in ("POST /sandboxes/from-vm", "GET /sandboxes/vm_box"):
            return 200, {"id": "vm_box", "state": "ready", "class": "vm"}
        if call == "POST /toolbox/box/processes":
            return 201, {"id": "p", "state": "running"}
        if call == "GET /toolbox/box/processes/p/logs":
            return 200, {"frames": [{"channel": "stdout", "data": "ok"}], "eof": True}
        if call == "GET /toolbox/box/processes/p":
            return 200, {"id": "p", "state": "terminal", "exitCode": 0}
        if call == "POST /toolbox/box/files/upload":
            self.uploads.append(path)
            return 200, {}
        if call == "POST /toolbox/box/files/permissions":
            return 200, {}
        if call in ("GET /toolbox/box/files/download", "GET /sandboxes/vm_box/file"):
            return 200, b"file"
        if call == "POST /sandboxes/vm_box/exec":
            return 201, {"jobId": "job", "state": "running"}
        if call == "POST /sandboxes/vm_box/exec/job/cancel":
            return 200, {}
        if call == "GET /sandboxes/vm_box/exec/job":
            return 200, {"state": "cancelled"}
        if call == "POST /sandboxes/vm_box/computer":
            return 200, {"ok": True}
        if call in ("PUT /sandboxes/box/archive", "PUT /sandboxes/vm_box/archive"):
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                self.archives.append((path, archive.getnames()))
            return 200, {}
        if call.startswith("DELETE /sandboxes/"):
            return 200, {}
        return 400, {"message": "Unknown operation"}

    def test_keyed_image_and_running_command_keep_credentials(self):
        self.use(self.a)
        box = Sandbox.create("alpine")
        job = box.start("run")
        self.use(self.b, "/v1/sandbox")
        other = Sandbox.create("alpine")
        self.assertEqual(box.id, other.id)
        self.assertEqual(job.wait().stdout, "ok")
        self.assertEqual(box.info()["state"], "ready")
        self.assertEqual(box.files.read("x"), b"file")
        source = self.folder / "original name.txt"
        source.write_text("hello")
        box.files.upload(source)
        self.assertEqual(self.uploads, ["/workspace/original name.txt"])
        box.delete()
        self.assertEqual(self.a.requests[-1], "DELETE /sandboxes/box")
        self.assertEqual(self.b.requests, ["POST /v1/sandbox/sandboxes"])
        other.delete()
        self.assertEqual(self.b.requests[-1], "DELETE /v1/sandbox/sandboxes/box")

    def test_clone_reconnect_files_and_command_keep_fleet_prefix(self):
        self.use(self.a, "/v1/sandbox")
        box = Sandbox.create_from_vm("dev")
        connected = Sandbox.connect(box.id)
        job = connected.start(["echo", "hello"])
        self.use(self.b)
        box.computer.press("Enter")
        self.assertEqual(connected.files.read("x"), b"file")
        self.assertEqual(job.cancel().state, "cancelled")
        connected.delete()
        self.assertIn("POST /v1/sandbox/sandboxes/vm_box/computer", self.a.requests)
        self.assertIn("POST /v1/sandbox/sandboxes/vm_box/exec/job/cancel", self.a.requests)
        self.assertEqual(self.a.requests[-1], "DELETE /v1/sandbox/sandboxes/vm_box")
        self.assertEqual(self.b.requests, [])

    def test_failed_startup_cleans_up_on_original_host(self):
        def switch(request, call):
            request.body()
            if call == "POST /sandboxes":
                self.use(self.b)
                return 202, {"id": "box", "status": "booting"}
            if call == "GET /sandboxes/box":
                return 200, {"id": "box", "status": "failed", "error": "Startup failed"}
            return 200, {}

        self.use(self.a)
        self.a.handle = switch
        with self.assertRaisesRegex(SandboxError, "Startup failed"):
            Sandbox.create("alpine")
        self.assertEqual(self.a.requests, ["POST /sandboxes", "GET /sandboxes/box", "DELETE /sandboxes/box"])
        self.assertEqual(self.b.requests, [])

    def test_discovery_refresh_stays_on_original_socket(self):
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.a.path
        box = Sandbox.create("alpine", keep=True)
        self.a.key = "refreshed-on-a"
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.b.path
        self.use(self.b)
        self.assertEqual(box.info()["state"], "ready")
        box.delete()
        self.assertEqual(self.a.requests.count("discovery"), 2)
        self.assertEqual(self.a.requests[-1], "DELETE /v1/sandboxes/box")
        self.assertEqual(self.b.requests, [])

    def test_hold_reconnect_stays_on_original_socket(self):
        first, second = threading.Event(), threading.Event()

        def hold(request, call):
            if call == "GET /sandboxes/box/hold":
                if first.is_set():
                    second.set()
                    return 200, {"state": "ended"}
                self.use(self.b)
                first.set()
                return 200, b""
            return self.handle(request, call)

        self.a.handle = hold
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.a.path
        with Sandbox.create("alpine"):
            self.assertTrue(first.wait(3))
            self.assertTrue(second.wait(3))
        self.assertEqual(self.a.requests[-1], "DELETE /v1/sandboxes/box")
        self.assertEqual(self.b.requests, [])

    def test_credentials_are_private_and_never_replaced_after_401(self):
        url = self.use(self.a)
        box = Sandbox.connect("vm_box")
        shown = repr((box, box.files, box.computer, vars(box)))
        self.a.handle = lambda request, call: (401, {"message": f"Unauthorized at {url} with {self.a.key}"})
        self.use(self.b)
        with self.assertRaises(SandboxError) as failure:
            box.delete()
        self.assertEqual(failure.exception.status, 401)
        self.assertEqual(self.a.requests.count("DELETE /sandboxes/vm_box"), 1)
        self.assertEqual(self.b.requests, [])
        for secret in (url, self.a.key, self.b.key):
            self.assertNotIn(secret, shown + repr(failure.exception))
        os.environ["VMPAL_API_KEY"] = self.b.key + "\n"
        with self.assertRaises(SandboxError) as invalid:
            Sandbox.list()
        self.assertNotIn(self.b.key, str(invalid.exception))
        self.assertEqual(self.b.requests, [])

    def test_single_file_keeps_basename_by_default(self):
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.a.path
        source = self.folder / "a b.py"
        source.write_text("print(42)")
        for box in (Sandbox.create("alpine", keep=True), Sandbox.create_from_vm("dev")):
            with box:
                box.files.upload(source)
                box.files.upload(source, "/workspace")
                box.files.upload(source, "/other/")
                box.files.upload(source, "/workspace/rename.py")
        self.assertEqual(self.archives, [
            ("/workspace", [source.name]), ("/workspace", [source.name]),
            ("/other", [source.name]), ("/workspace", ["rename.py"]),
        ] * 2)


if __name__ == "__main__":
    unittest.main()
