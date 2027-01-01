"""Isolated tests for private PTY links and human handoffs."""
import contextlib
import json
import threading
import unittest
from datetime import datetime, timedelta, timezone

from libraries import Server, scratch
from vmpal import SandboxClient, SandboxError


LINUX = "cafef00df00d"
CLONE = "vm_7cd02f1d-731b-42c1-96aa-f3dd5cfde718"
SESSION = "aaaa1111-bbbb-4ccc-8ddd-eeeeeeeeeeee"


class BrowserTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.requests = []
        self.states = []
        self.override = {}
        server = Server(stack.enter_context(scratch()), self.handle, key="client-secret")
        stack.callback(server.stop)
        self.url = server.asked()[1]["url"].removesuffix("/v1") + "/v1/sandbox"
        self.client = SandboxClient(url=self.url, api_key="client-secret")

    def handle(self, req, route):
        if req.command == "GET":
            return 200, {"id": req.path.rsplit("/", 1)[1], "status": "running"}
        body = json.loads(req.body() or b"{}")
        self.requests.append((req.command, req.path, body))
        if req.path.endswith("/status"):
            return 200, {"state": self.states.pop(0) if self.states else "cancelled"}
        if req.path.endswith("/cancel"):
            return 200, {"state": "cancelled"}
        ops = ["terminal:pty"] if req.path.endswith("/terminal-token") else ["live:view", "live:control", "live:handoff"]
        grant = dict(token_type="Bearer", access_token="vmpal_sb_private", session_id=SESSION,
                     operations=ops, ports=[], url="https://untrusted.invalid",
                     expires_at=(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat())
        grant.update(self.override)
        return 201, grant

    def check_link(self, link, path):
        self.assertEqual(link.url, self.url + path + "/vmpal_sb_private")
        self.assertNotRegex(repr(link) + json.dumps(link, default=str), "client-secret|sb_private")

    def test_terminal(self):
        box = self.client.connect(LINUX)
        self.check_link(box.web_terminal(), "/terminal#" + LINUX)
        self.assertEqual(self.requests, [("POST", "/v1/sandbox/sandboxes/" + LINUX + "/terminal-token",
                                         {"ttl_seconds": 600})])
        for value in (True, 0, 1.5, 3601):
            with self.assertRaises(SandboxError):
                box.web_terminal(ttl_seconds=value)
        with self.assertRaises(SandboxError):
            self.client.connect(CLONE).web_terminal()
        self.assertEqual(len(self.requests), 1)
        for self.override in (dict(ports=[80]), dict(operations=["toolbox:exec"])):
            with self.assertRaises(SandboxError) as error:
                box.web_terminal()
            self.assertNotIn("sb_private", str(error.exception))

    def test_handoff(self):
        box = self.client.connect(CLONE)
        self.states = ["controlling", "returned"]
        path = "/v1/sandbox/sandboxes/" + CLONE + "/handoff"
        seen = []
        box.request_handoff(on_link=seen.append, timeout_seconds=90)
        self.assertEqual(len(seen), 1)
        self.check_link(seen[0], "/live#" + CLONE)
        self.assertEqual(self.requests, [("POST", path, {"ttl_seconds": 90})] +
                         [("POST", path + "/" + SESSION + "/status", {})] * 2)

    def test_handoff_cancellation(self):
        box = self.client.connect(LINUX)
        cancel = threading.Event()
        with self.assertRaisesRegex(SandboxError, "cancelled"):
            box.request_handoff(on_link=lambda link: cancel.set(), cancel=cancel)
        self.assertTrue(self.requests[-1][1].endswith("/" + SESSION + "/cancel"))

        def refused(_):
            raise ValueError("delivery failed")

        with self.assertRaisesRegex(ValueError, "delivery failed"):
            box.request_handoff(on_link=refused)
        self.assertEqual(sum(path.endswith("/cancel") for _, path, _ in self.requests), 2)
        self.override = {"ports": [80]}
        with self.assertRaises(SandboxError):
            box.request_handoff(on_link=lambda _: self.fail("shared an elevated grant"))
        self.assertTrue(self.requests[-1][1].endswith("/" + SESSION + "/cancel"))
        self.override = {"session_id": "../another"}
        with self.assertRaises(SandboxError):
            box.request_handoff(on_link=lambda _: self.fail("shared an invalid grant"))

    def test_handoff_timeout(self):
        box = self.client.connect(LINUX)
        self.states = ["waiting"]
        self.override["expires_at"] = (datetime.now(timezone.utc) + timedelta(milliseconds=150)).isoformat()
        with self.assertRaises(TimeoutError):
            box.request_handoff(on_link=lambda _: None)
        self.assertTrue(self.requests[-1][1].endswith("/cancel"))
