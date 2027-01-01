"""Persistent Linux sandbox and local disk tests. No VMPal installation needed."""

import contextlib
import json
import os
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import Sandbox, SandboxError
from vmpal._client import Client, _ENV_PAIRS
from vmpal._lifecycle import Image, Volume


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {key: "" for pair in _ENV_PAIRS for key in pair}))
        self.steps = []
        self.calls = []
        self.server = Server(stack.enter_context(scratch()), self.handle, key="test-original-key")
        handler = self.server.web.RequestHandlerClass
        handler.do_PATCH = handler.do_POST
        stack.callback(self.server.stop)
        self.base = self.server.asked()[1]["url"].removesuffix("/v1")
        self.use()

    def use(self, prefix=""):
        os.environ.update(VMPAL_V1_API_URL=self.base + prefix, VMPAL_API_KEY=self.server.key)

    def handle(self, request, route):
        route = route.replace(" /sandbox/", " /", 1)
        query = parse_qs(urlsplit(request.path).query)
        self.calls.append((route, json.loads(request.body() or b"{}"), query))
        if not self.steps or self.steps[0][0] != route:
            return 400, {"message": f"Unexpected {route}"}
        _, status, value = self.steps.pop(0)
        return status, value

    def expect(self, route, value, status=200):
        self.steps.append((route, status, value))

    def tearDown(self):
        self.assertEqual(self.steps, [])

    def test_create_and_manage_persistent_sandbox(self):
        for prefix in ("", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                self.use(prefix)
                self.expect("POST /sandboxes", {"id": "a", "status": "booting"}, 202)
                self.expect("GET /sandboxes/a", {"id": "a", "status": "running"})
                box = Sandbox.create("alpine", persistent=True, wake_on_request=True, idle_seconds=-1, on_timeout="stop",
                                     labels={"kind": "job"}, user="builder", env={"TASK": "test"})
                body = self.calls[-2][1]
                self.assertEqual(body["lifecycle_policy"], {
                    "idle_expiry_seconds": -1, "timeout_seconds": 43200, "on_timeout": "stop", "wake_on_request": True,
                })
                self.assertTrue(body["persistent"])
                self.assertEqual(body["user"], "builder")
                self.assertEqual(body["env"], {"TASK": "test"})
                self.assertEqual(body["labels"], {"kind": "job"})
                self.assertEqual(body["network_policy"], {"block_all": True})
                os.environ["VMPAL_API_KEY"] = "other-key"
                for operation, action, target in [
                    (box.stop, "stop", "stopped"), (box.boot, "start", "running"),
                    (box.restart, "restart", "running"), (box.pause, "pause", "paused"), (box.resume, "resume", "running"),
                ]:
                    self.expect(f"POST /sandboxes/a/{action}", {"id": "a"}, 202)
                    if action == "restart":
                        self.expect("GET /sandboxes/a", {"id": "a", "status": "stopping"})
                    self.expect("GET /sandboxes/a", {"id": "a", "status": target})
                    operation(timeout=5)
                    self.assertEqual(self.calls[-1][2]["wait"], [target])
                self.expect("PATCH /sandboxes/a/lifecycle-policy", {})
                box.set_lifecycle(wake_on_request=False, on_idle_timeout="stop")
                self.assertEqual(self.calls[-1][1], {"wake_on_request": False, "on_idle_timeout": "stop"})
                self.expect("PUT /sandboxes/a/labels", {})
                box.set_labels({})
                self.assertEqual(self.calls[-1][1], {"labels": {}})
                self.expect("POST /sandboxes/a/reset-idle-timer", {})
                box.reset_idle_timer()

    def test_keyed_list_and_info_preserve_creation_metadata(self):
        record = {"id": "a", "status": "running", "class": "linux", "created_at": "2027-01-01T01:00:00Z"}
        for prefix in ("", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                self.use(prefix)
                self.expect("GET /sandboxes", {"sandboxes": [record]})
                self.expect("GET /sandboxes/a", record)
                for result in (Sandbox.list()[0], Sandbox("a").info()):
                    self.assertEqual(result["class"], "linux")
                    self.assertEqual(result["created_at"], record["created_at"])
                    self.assertEqual(result["created"], record["created_at"])

    def test_disk_copy_request_timeouts(self):
        box = Sandbox("a")
        with mock.patch.object(Client, "open", autospec=True, side_effect=Client.open) as opened:
            for timeout in (3, 120, 900):
                self.expect("POST /sandboxes/a/fork", {"id": "child", "forked_from": "a", "status": "stopped"}, 202)
                box.fork(timeout=timeout)
                self.assertEqual(opened.call_args.args[5], timeout)
            self.expect("POST /sandboxes/a/images", {"id": "disk"}, 202)
            self.expect("GET /images/disk", {"id": "disk", "name": "build", "status": "ready", "disk_mib": 4096})
            box.capture_image("build")
            self.assertEqual([call.args[5] for call in opened.call_args_list[-2:]], [600, 60])

    def test_reconnect_paused_and_stopped(self):
        first = {"id": "a", "name": "Build box", "status": "paused", "persistent": True,
                 "lifecycle_policy": {"wake_on_request": True}}
        second = {"id": "b", "status": "stopped", "persistent": True}
        self.expect("GET /sandboxes", {"sandboxes": [first], "next_cursor": "a"})
        self.expect("GET /sandboxes", {"sandboxes": [second]})
        boxes = Sandbox.list()
        self.assertEqual([item["state"] for item in boxes], ["paused", "stopped"])
        self.assertTrue(boxes[0]["persistent"] and boxes[0]["wake_on_request"])
        self.expect("GET /sandboxes", {"sandboxes": [first, second]})
        self.assertEqual(Sandbox.connect("Build box").id, "a")
        self.expect("GET /sandboxes/b", second)
        self.assertEqual(Sandbox.connect("b").id, "b")

    def test_failed_restart_and_timeout_never_delete_source(self):
        box = Sandbox("a")
        self.expect("POST /sandboxes/a/restart", {"id": "a"}, 202)
        self.expect("GET /sandboxes/a", {"id": "a", "status": "running", "error": "disk failed test-original-key"})
        with self.assertRaisesRegex(SandboxError, r"disk failed \[key\]"):
            box.restart()
        self.expect("POST /sandboxes/a/stop", {"id": "a"}, 202)
        self.expect("GET /sandboxes/a", {"id": "a", "status": "stopping"})
        with mock.patch("vmpal._lifecycle.time") as clock:
            clock.monotonic.side_effect = [0, 1, 2, 6]
            with self.assertRaisesRegex(SandboxError, "Timed out"):
                box.stop(timeout=5)
        self.assertFalse(any(route.startswith("DELETE") for route, *_ in self.calls))
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.assertRaisesRegex(SandboxError, "timeout"):
                box.stop(timeout=timeout)

    def test_disk_fork_keeps_client_and_only_cleans_failed_child(self):
        self.use("/v1/sandbox")
        box = Sandbox("source")
        os.environ["VMPAL_API_KEY"] = "other-key"
        for identifier, status in (("child", "booting"), ("cold", "stopped")):
            self.expect("POST /sandboxes/source/fork", {"id": identifier, "forked_from": "source", "status": status}, 202)
            if status == "booting":
                self.expect("GET /sandboxes/child", {"id": identifier, "status": "running"})
            child = box.fork("work")
            self.assertEqual(child.id, identifier)
            self.assertIs(child._client, box._client)
        self.assertEqual(self.calls[0][1], {"name": "work", "memory": False})
        self.expect("POST /sandboxes/source/fork", {"id": "source", "forked_from": "source", "status": "booting"})
        with self.assertRaisesRegex(SandboxError, "fork identity"):
            box.fork()
        self.expect("POST /sandboxes/source/fork", {"id": "other", "forked_from": "wrong", "status": "booting"})
        with self.assertRaisesRegex(SandboxError, "fork identity"):
            box.fork()
        self.expect("POST /sandboxes/source/fork", {"id": "bad", "forked_from": "source", "status": "booting"})
        self.expect("GET /sandboxes/bad", {"id": "bad", "status": "stopped", "error": "boot failed"})
        self.expect("DELETE /sandboxes/bad", {})
        with self.assertRaisesRegex(SandboxError, "boot failed"):
            box.fork()
        self.assertEqual([route for route, *_ in self.calls if route.startswith("DELETE")], ["DELETE /sandboxes/bad"])

    def test_interrupted_creation_cleans_known_child(self):
        self.expect("POST /sandboxes", {"id": "new", "status": "booting"})
        self.expect("DELETE /sandboxes/new", {})
        with mock.patch("vmpal._fleet.wait_ready", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                Sandbox.create("alpine", persistent=True)
        self.expect("POST /sandboxes/a/fork", {"id": "new", "forked_from": "a", "status": "booting"})
        self.expect("DELETE /sandboxes/new", {})
        with mock.patch.object(Sandbox, "_wait_for", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                Sandbox("a").fork()

    def test_local_image_capture_and_storage_lookup(self):
        image = {"id": "disk", "name": "build", "disk_mib": 8192, "status": "ready", "created_at": "2027-01-01"}
        box = Sandbox("a")
        os.environ["VMPAL_API_KEY"] = "other-key"
        self.expect("POST /sandboxes/a/images", {"id": "disk", "status": "ready"}, 202)
        self.expect("GET /images/disk", image)
        result = box.capture_image("build")
        self.assertIsInstance(result, Image)
        self.assertEqual(result.disk_mib, 8192)
        self.assertEqual(result.created_at, "2027-01-01")
        self.use()
        self.expect("GET /images/build", image)
        self.assertEqual(Sandbox.get_image("build"), result)
        self.expect("GET /images", {"images": [image]})
        self.assertEqual(Sandbox.list_images(), [result])
        self.expect("POST /sandboxes", {"id": "copy", "status": "running"})
        Sandbox.create(result.id)
        self.assertEqual(self.calls[-1][1]["image"], "disk")
        self.expect("DELETE /images/disk", b"", 204)
        Sandbox.delete_image(result.id)

    def test_local_volumes_and_busy_deletion(self):
        volume = {"id": "vol_data", "name": "data", "size_gib": 4, "status": "ready", "type": "disk"}
        self.expect("POST /volumes", volume, 201)
        result = Sandbox.create_volume("data", size_gib=4)
        self.assertIsInstance(result, Volume)
        self.assertEqual(result.size_gib, 4)
        self.assertEqual(self.calls[-1][1], {"name": "data", "size_gib": 4})
        self.expect("GET /volumes/data", volume)
        self.assertEqual(Sandbox.get_volume("data"), result)
        self.expect("GET /volumes", {"volumes": [volume], "next_cursor": "one"})
        self.expect("GET /volumes", {"volumes": [], "next_cursor": None})
        self.assertEqual(Sandbox.list_volumes(), [result])
        self.assertEqual(self.calls[-1][2], {"cursor": ["one"]})
        mount = {"volume": result.id, "mount_path": "/mnt/data"}
        self.expect("POST /sandboxes", {"id": "b", "status": "running"})
        box = Sandbox.create("alpine", persistent=True, volumes=[mount])
        self.assertEqual(self.calls[-1][1]["volumes"], [mount])
        self.expect("DELETE /volumes/vol_data", {"message": "busy"}, 409)
        with self.assertRaises(SandboxError) as failure:
            Sandbox.delete_volume(result.id)
        self.assertEqual(failure.exception.status, 409)
        self.expect("DELETE /sandboxes/b", {})
        box.delete()
        self.expect("DELETE /volumes/vol_data", b"", 204)
        Sandbox.delete_volume(result.id)

    def test_invalid_routes_options_and_cursors(self):
        for name in (".", "..", "../evil", "%2F", "search"):
            with self.assertRaises(SandboxError):
                Sandbox.delete_volume(name)
            with self.assertRaises(SandboxError):
                Sandbox.delete_image(name)
        for size in (False, 0, 2.5, 513):
            with self.assertRaises(SandboxError):
                Sandbox.create_volume("data", size)
        for options in ({"wake_on_request": True}, {"on_timeout": "stop"},
                        {"volumes": [{"volume": "data", "mount_path": "/mnt/scratch"}]},
                        {"volumes": [{"volume": "data", "mount_path": "/mnt/data", "read_only": True}]}):
            with self.assertRaises(SandboxError):
                Sandbox.create("alpine", **options)
        clone = Sandbox("vm_clone")
        with self.assertRaisesRegex(SandboxError, "Linux image"):
            clone.pause()
        with self.assertRaisesRegex(SandboxError, "Linux image"):
            clone.capture_image("demo")
        with mock.patch.object(Client, "current", return_value=Client("/no-socket")):
            with self.assertRaisesRegex(SandboxError, "VMPAL_API_KEY"):
                Sandbox.create("alpine", persistent=True)
            with self.assertRaisesRegex(SandboxError, "Settings"):
                Sandbox.list_images()
        self.assertFalse(self.calls)
        for token in ("first", "second", "first"):
            self.expect("GET /images", {"images": [], "next_cursor": token})
        with self.assertRaisesRegex(SandboxError, "repeated"):
            Sandbox.list_images()


if __name__ == "__main__":
    unittest.main()
