"""Run with PYTHONPATH=Python/src python3 Tests/test_endpoint.py."""

import contextlib
import http.client
import io
import json
import os
import socket
import tarfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import Sandbox, SandboxClient, SandboxError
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

    def test_matrix_and_fleet_build(self):
        from vmpal import MatrixTarget
        image = "vmpal-image-12345678-1234-1234-1234-123456789abc"
        self.use(self.a, "/v1/sandbox")
        seen = []
        both = threading.Barrier(2)

        def handle(request, call):
            route = call.replace(" /sandbox/", " /", 1)
            body = request.body()
            seen.append((route, body))
            if route == "POST /images/build":
                return 200, {"id": image, "status": "ready", "logs": "COPY"}
            if route == "POST /sandboxes/from-vm":
                both.wait(timeout=3)
                return 200, {"id": "vm_" + json.loads(body)["vm"], "state": "ready", "class": "vm"}
            if route.endswith("/exec"):
                fail = json.loads(body)["command"][0] == "cmd.exe"
                return 200, {"state": "failed" if fail else "succeeded", "exitCode": 7 if fail else 0, "jobId": "job"}
            if route.startswith("DELETE "):
                return 200, {}
            return 400, {}

        self.a.handle = handle
        recipe = "FROM alpine\nCOPY marker /marker"
        for opts in [{}, {"fleet_name": "ci", "network": "internet"}]:
            with self.assertRaises(SandboxError):
                Sandbox.build_image(recipe, **opts)
        with self.assertRaises(SandboxError):
            Sandbox.run_matrix(["id"], [MatrixTarget("a", vm="mac"), MatrixTarget("a", image="alpine")])
        self.assertEqual(seen, [])
        built = Sandbox.build_image(recipe, fleet_name="ci", files={"marker": "file-data"})
        self.assertEqual(built.image_id, image)
        self.assertIn(b"file-data", seen[0][1])
        self.assertEqual(Sandbox.list_builds(image)[0], built)
        rows = Sandbox.run_matrix(["uname"], [
            MatrixTarget("macOS", vm="mac", computer="Build Mac"),
            MatrixTarget("Windows", vm="win", command=["cmd.exe", "/c", "exit 7"])])
        for row in rows:
            if row.error:
                raise row.error
        self.assertEqual([(r.name, r.ok, r.result.exit_code) for r in rows],
                         [("macOS", True, 0), ("Windows", False, 7)])
        self.assertEqual(sum(route.startswith("DELETE ") for route, _ in seen), 2)
        self.assertTrue(any(b"Build Mac" in body for _, body in seen))

    def test_concurrent_clients_bind_every_operation_and_handle(self):
        start = threading.Barrier(4)
        for server, site in [(self.a, "a"), (self.b, "b")]:
            def handle(request, call, site=site):
                route = call.replace(" /sandbox/", " /", 1)
                if route in ("GET /sandboxes", "GET /sandboxes/search"):
                    return 200, {"sandboxes": [{"id": "box", "status": "running", "name": site}],
                                 "total": 1, "total_relation": "eq"}
                if route == "GET /toolbox/box/files/download":
                    return 200, site.encode()
                if route == "GET /volumes":
                    return 200, {"volumes": [{"id": "vol_x", "size_gib": 1, "name": site, "status": "ready"}]}
                return self.handle(request, call)
            server.handle = handle

        first = SandboxClient(url=self.use(self.a), api_key=self.a.key)
        other = SandboxClient(url=self.use(self.b, "/v1/sandbox") + "/", api_key=self.b.key)
        snapshot = SandboxClient()
        os.environ.update(VMPAL_V1_API_URL="invalid", VMPAL_API_KEY="wrong")
        before = os.environ.copy()

        def job(client, site):
            start.wait(timeout=5)
            with client.create("alpine") as box:
                self.assertEqual(client.connect(box.id).files.read_text("x"), site)
                self.assertEqual(client.list()[0]["name"], site)
                self.assertEqual(box.find_by_name(site)[0]["id"], "box")
                self.assertEqual(client.list_volumes()[0].name, site)
                self.assertEqual(box.exec("run").stdout, "ok")

        with ThreadPoolExecutor(max_workers=4) as pool:
            pending = [pool.submit(job, client, site)
                       for client, site in [(first, "a"), (other, "b"), (first, "a"), (snapshot, "b")]]
            for future in pending:
                future.result(10)
        self.assertEqual(os.environ.copy(), before)
        self.assertTrue(all(" /v1/sandbox/" in route for route in self.b.requests))
        self.assertEqual(self.a.requests.count("DELETE /sandboxes/box"), 2)
        self.assertEqual(self.b.requests.count("DELETE /v1/sandbox/sandboxes/box"), 2)
        self.assertNotIn(self.a.key, repr(first))
        with self.assertRaises(AttributeError):
            first._client = other._client

    def test_explicit_socket_does_not_use_configured_settings(self):
        self.use(self.b)
        local = SandboxClient(socket=Path(self.a.path))
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.b.path
        with local.create("alpine", keep=True) as box:
            self.a.key = "new-key"
            self.assertEqual(box.info()["id"], "box")
        self.assertEqual(self.a.requests.count("discovery"), 2)
        self.assertEqual(self.a.requests[-1], "DELETE /v1/sandboxes/box")
        self.assertEqual(self.b.requests, [])

    def test_clients_refuse_invalid_or_partial_settings_without_fallback(self):
        url = self.use(self.a)
        for options in [dict(url=url), dict(api_key=self.b.key), dict(socket=""), dict(socket="\0"),
                        dict(socket=False), dict(url=url, api_key=self.a.key, socket=self.b.path),
                        dict(url=url + "?secret", api_key=self.a.key), dict(url=url, api_key=""),
                        dict(url=url, api_key=self.b.key + "\n"), dict(url="https://user:pass@example.com", api_key=self.b.key)]:
            with self.subTest(fields=list(options)), self.assertRaises(SandboxError) as error:
                SandboxClient(**options)
            for private in (url, self.a.key, self.b.key, "user:pass"):
                self.assertNotIn(private, str(error.exception))
        self.assertEqual(self.a.requests + self.b.requests, [])

    def test_legacy_settings_cannot_silently_change_destinations(self):
        url = self.b.asked()[1]["url"]
        os.environ.update(VMPAL_SANDBOX_SOCKET=self.a.path, DAYTONA_V2_API_URL=url, DAYTONA_API_KEY=self.b.key)
        with Sandbox.create("alpine", keep=True):
            pass
        before = self.a.requests.copy()
        for old in [dict(VMPAL_SANDBOX_URL=url), dict(VMPAL_SANDBOX_KEY=self.b.key),
                    dict(VMPAL_SANDBOX_URL=url, VMPAL_SANDBOX_KEY=self.b.key)]:
            with mock.patch.dict(os.environ, old):
                with self.assertRaisesRegex(SandboxError, "VMPAL_V1_API_URL and VMPAL_API_KEY"):
                    SandboxClient()
                self.assertEqual(self.a.requests, before)
                self.use(self.a)
                Sandbox.connect("box")
                before = self.a.requests.copy()
        self.assertEqual(self.b.requests, [])

    def test_clone_keys_are_hyphenated_uuids_even_over_native_socket(self):
        seen = []
        def handle(request, call):
            seen.append(json.loads(request.body())["idempotency_key"])
            return 200, {"id": "vm_box", "state": "ready", "class": "vm"}

        self.a.handle = handle
        key = "CDF01E75-0c11-4325-9d1f-9b75428327d1"
        for client in (SandboxClient(socket=self.a.path), SandboxClient(url=self.use(self.a), api_key=self.a.key)):
            for invalid in ("", "string", key.replace("-", ""), "{" + key + "}", key + " ", 123):
                with self.assertRaisesRegex(SandboxError, "UUID"):
                    client.create_from_vm("Dev", idempotency_key=invalid)
            client.create_from_vm("Dev", idempotency_key=key)
        self.assertEqual(seen, [key, key])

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

    def test_native_hold_starts_before_explicit_wait(self):
        held = threading.Event()
        polls = []

        def handle(request, call):
            if call == "POST /sandboxes":
                request.body()
                return 202, {"id": "box", "state": "creating"}
            if call == "GET /sandboxes/box/hold":
                held.set()
                return 200, {"state": "ended"}
            if call == "GET /sandboxes/box":
                polls.append(parse_qs(urlsplit(request.path).query))
            return self.handle(request, call)

        self.a.handle = handle
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.a.path
        with Sandbox.create("alpine", wait=False) as box:
            self.assertTrue(held.wait(3))
            self.assertEqual(polls, [])
            self.use(self.b, "/v1/sandbox")
            self.assertEqual(box.wait()["state"], "ready")
            self.assertEqual(polls, [{"wait": ["25"]}])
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
