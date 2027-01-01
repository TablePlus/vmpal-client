"""Persistent Linux sandbox and local disk tests. No VMPal installation needed."""

import contextlib
import json
import os
import threading
import time
from email.utils import formatdate
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import (Sandbox, SandboxError, AuthenticationError, BadRequestError, CapacityError, ConflictError,
                   ForbiddenError, NotFoundError, RateLimitError, RequestTimeoutError, ServiceUnavailableError)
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
        _, status, value, retry_after = self.steps.pop(0)
        if retry_after is not None:
            body = json.dumps(value).encode()
            request.send_response(status)
            request.send_header("Retry-After", str(retry_after))
            request.send_header("Content-Length", str(len(body)))
            request.end_headers()
            request.wfile.write(body)
            return None
        return status, value

    def expect(self, route, value, status=200, retry_after=None):
        self.steps.append((route, status, value, retry_after))

    def tearDown(self):
        self.assertEqual(self.steps, [])

    def test_typed_errors_and_capacity_metadata(self):
        busy = dict(message="busy", code="LIMIT_EXCEEDED", trace_id="trace-42", retryable=True)
        self.expect("POST /sandboxes", busy, 429, formatdate(time.time() + 60, usegmt=True))
        with self.assertRaises(CapacityError) as caught:
            Sandbox.create("alpine")
        error = caught.exception
        self.assertIsInstance(error, RateLimitError)
        self.assertIsInstance(error, SandboxError)
        self.assertTrue(error.retryable)
        self.assertGreater(error.retry_after, 55)
        self.assertEqual((error.status, str(error), error.code, error.trace_id), (429, "busy", "LIMIT_EXCEEDED", "trace-42"))
        self.assertEqual(len(self.calls), 1)
        for status, kind in [(400, BadRequestError), (401, AuthenticationError), (403, ForbiddenError),
                             (404, NotFoundError), (409, ConflictError), (504, RequestTimeoutError),
                             (503, ServiceUnavailableError)]:
            self.expect("POST /sandboxes", busy, status, 0)
            with self.assertRaises(kind):
                Sandbox.create("alpine", capacity_retry=1)
        for data in [dict(code="SANDBOX_CAPACITY_EXHAUSTED"),
                     dict(code="LIMIT_EXCEEDED", message="All sandbox slots are in use. Try again shortly.")]:
            self.expect("POST /sandboxes", data, 429)
            with self.assertRaises(CapacityError):
                Sandbox.create("alpine")

    def test_capacity_retry_frozen_payload_and_idempotency_key(self):
        for prefix in ("", "/v1/sandbox"):
            self.use(prefix)
            for clone in (False, True):
                path = "POST /sandboxes/from-vm" if clone else "POST /sandboxes"
                self.expect(path, dict(message="busy", code="LIMIT_EXCEEDED", retryable=True), 429, 0)
                self.expect(path, dict(id="vm_x", state="ready") if clone else dict(id="x", status="running"))
                if clone:
                    box = Sandbox.create_from_vm("Dev", capacity_retry=1)
                else:
                    box = Sandbox.create("alpine", capacity_retry=1)
                self.assertEqual(box.id, "vm_x" if clone else "x")
                self.assertEqual(self.calls[-1], self.calls[-2])
                self.assertTrue(self.calls[-1][1]["idempotency_key"])
                self.assertNotIn("capacity_retry", self.calls[-1][1])

    def test_explicit_keys_survive_capacity_retries(self):
        for method, name, route, key, response in [
            (Sandbox.create, "alpine", "POST /sandboxes", "job-123", dict(id="x", status="running")),
            (Sandbox.create_from_vm, "Dev", "POST /sandboxes/from-vm",
             "19a25187-e54d-4f7b-8c6c-25e4bf1dbc36", dict(id="vm_x", state="ready")),
        ]:
            self.expect(route, dict(code="LIMIT_EXCEEDED", retryable=True), 429, 0)
            self.expect(route, response)
            method(name, capacity_retry=1, idempotency_key=key)
            self.assertEqual(self.calls[-1], self.calls[-2])
            self.assertEqual(self.calls[-1][1]["idempotency_key"], key)

    def test_capacity_retry_budget_and_cancel(self):
        busy = dict(code="LIMIT_EXCEEDED", retryable=True)
        event = threading.Event()
        event.set()
        for options in [dict(capacity_retry=1), dict(capacity_retry=10, timeout=1),
                        dict(capacity_retry=10, retry_cancel=event)]:
            self.expect("POST /sandboxes", busy, 429, 3)
            with self.assertRaises(CapacityError) as e:
                Sandbox.create("alpine", **options)
            self.assertEqual(e.exception.retry_after, 3)
        for data in [dict(busy, retryable=False), dict(busy, retryable="true"), dict(busy, code="PLAN_QUOTA"),
                     dict(code="LIMIT_EXCEEDED", message="quota")]:
            self.expect("POST /sandboxes/from-vm", data, 429, 0)
            with self.assertRaises(RateLimitError) as rate:
                Sandbox.create_from_vm("Dev", capacity_retry=2)
            self.assertFalse(rate.exception.retryable)
        with self.assertRaisesRegex(SandboxError, "capacity_retry"):
            Sandbox.create_from_vm("Dev", capacity_retry=-1)
        os.environ.update(VMPAL_V1_API_URL="", VMPAL_API_KEY="")
        with self.assertRaisesRegex(SandboxError, "Settings"):
            Sandbox.create("alpine", capacity_retry=1)
        self.assertEqual(len(self.calls), 7)

    def test_lazy_search_all_and_exact_names(self):
        def page(items, cursor=None):
            self.expect("GET /sandboxes/search", {"sandboxes": items, "total": len(items),
                                                "total_relation": "eq", "next_cursor": cursor})

        a = {"id": "a", "name": "CI & Test", "status": "running"}
        b = {"id": "vm_b", "name": a["name"], "class": "vm", "state": "ready"}
        for prefix in ("", "/v1/sandbox"):
            self.use(prefix)
            labels = {"job": "build"}
            count = len(self.calls)
            page([a], "C+/=")
            rows = Sandbox.search_all(status="ready", labels=labels, limit=1, cursor="start")
            self.assertEqual(len(self.calls), count)
            labels["job"] = "changed"
            os.environ["VMPAL_API_KEY"] = "different"
            self.assertEqual(next(rows)["id"], "a")
            self.assertEqual(len(self.calls), count + 1)
            self.assertEqual(self.calls[-1][2]["cursor"], ["start"])
            page([b])
            self.assertEqual([row["id"] for row in rows], ["vm_b"])
            self.assertEqual(self.calls[-1][2]["cursor"], ["C+/="])
            self.assertEqual(json.loads(self.calls[-1][2]["labels"][0]), {"job": "build"})
            self.use(prefix)
            page([a, {**a, "id": "gone", "status": "deleting"}], "next")
            page([b, {**a, "id": "other", "name": "ci & test"}])
            self.assertEqual([row["id"] for row in Sandbox.find_by_name(a["name"])], ["a", "vm_b"])
            self.assertEqual(self.calls[-1][2]["name"], [a["name"]])
            page([])
            self.assertEqual(Sandbox.find_by_name("missing"), [])
            page([], "loop")
            with self.assertRaisesRegex(SandboxError, "cursor"):
                list(Sandbox.search_all(cursor="loop"))
            with self.assertRaisesRegex(SandboxError, "blank"):
                Sandbox.find_by_name(" ")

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

    def test_discovery_and_deferred_start(self):
        for prefix in ("", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                self.use(prefix)
                starting = {"id": "a", "status": "booting"}
                ready = {"id": "a", "status": "running"}
                vm = {"id": "vm_b", "state": "ready", "class": "vm"}
                self.expect("POST /sandboxes", starting, 202)
                box = Sandbox.create("alpine", wait=False)
                self.assertNotIn("wait", self.calls[-1][1])
                self.expect("GET /sandboxes/a", starting)
                self.expect("GET /sandboxes/a", ready)
                self.assertEqual(box.wait()["state"], "ready")
                self.assertEqual(self.calls[-1][2]["wait"], ["running"])
                self.expect("POST /sandboxes/from-vm", dict(vm, state="creating"), 202)
                clone = Sandbox.create_from_vm("Dev", wait=False)
                self.expect("GET /sandboxes/vm_b", vm)
                self.assertEqual(clone.wait()["id"], "vm_b")
                self.expect("GET /sandboxes/batch-wait", {"sandboxes": [vm, starting]})
                batch = Sandbox.batch_wait(["a", "missing", "vm_b"], timeout=2)
                self.assertEqual([s["state"] for s in batch], ["creating", "ready"])
                self.assertEqual(self.calls[-1][2], {"ids": ["a,missing,vm_b"], "wait": ["running"], "timeout_ms": ["2000"]})
                self.expect("GET /sandboxes/search", {"sandboxes": [ready], "total": 3, "total_relation": "eq", "next_cursor": "b"})
                page = Sandbox.search("ci", labels={"job": "a&b"}, persistent=False, classes="linux",
                                      status=["ready", "creating"], sort="name", order="asc", limit=1, cursor="a")
                self.assertEqual((page.total, page.next_cursor, page.sandboxes[0]["state"]), (3, "b", "ready"))
                query = self.calls[-1][2]
                self.assertEqual(query["status"], ["running,queued,pending,assigned,booting"])
                self.assertEqual(json.loads(query["labels"][0]), {"job": "a&b"})
                self.assertEqual((query["persistent"], query["cursor"], query["class"]), (["false"], ["a"], ["linux"]))
                self.expect("GET /sandboxes/a", {"id": "a", "status": "failed", "error": "boot failed"})
                with self.assertRaisesRegex(SandboxError, "boot failed"):
                    box.wait()
                self.expect("GET /sandboxes/a", {"id": "x", "status": "running"})
                with self.assertRaisesRegex(SandboxError, "different"):
                    box.wait()

    def test_invalid_queries_do_not_send_requests(self):
        for ids in ([], ["a", "a"], ["x,y"], ["../z"], [str(i) for i in range(201)]):
            with self.assertRaises(SandboxError):
                Sandbox.batch_wait(ids)
        with self.assertRaises(SandboxError):
            Sandbox.batch_wait(["a"], timeout=61)
        with self.assertRaises(SandboxError):
            Sandbox.search(status="unknown")
        with self.assertRaises(SandboxError):
            Sandbox.search(limit=201)
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
