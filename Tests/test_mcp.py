"""Offline checks for delegated sandbox MCP credentials."""
import contextlib
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from libraries import Server, scratch
from vmpal import LiveView, MCPEndpoint, Sandbox, SandboxError
from vmpal._client import _ENV_PAIRS


CLONE = "vm_7cd02f1d-731b-42c1-96aa-f3dd5cfde718"


def expires(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class MCPTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {key: "" for pair in _ENV_PAIRS for key in pair}))
        self.requests = []
        self.override = {}
        server = Server(stack.enter_context(scratch()), self.handle, key="client-secret")
        stack.callback(server.stop)
        self.url = server.asked()[1]["url"].removesuffix("/v1")
        os.environ.update(VMPAL_V1_API_URL=self.url, VMPAL_API_KEY="client-secret")

    def handle(self, req, route):
        body = json.loads(req.body() or b"{}")
        self.requests.append((req.command, req.path, body))
        grant = dict(body, token_type="Bearer", access_token="vmpal_sb_never-log",
                     expires_at=expires(30), url="https://untrusted.invalid")
        if req.path.endswith("/desktop-token"):
            grant["ports"] = []
        grant.update(self.override)
        return 201, grant

    def test_local_and_fleet(self):
        for prefix in ("", "/v1/sandbox"):
            os.environ.update(VMPAL_V1_API_URL=self.url + prefix, VMPAL_API_KEY="client-secret")
            box = Sandbox("b")
            os.environ.update(VMPAL_V1_API_URL=self.url + "/wrong", VMPAL_API_KEY="different")
            endpoint = box.mcp_endpoint()
            self.assertIsInstance(endpoint, MCPEndpoint)
            self.assertEqual(self.requests[-1], ("POST", prefix + "/sandboxes/b/access-token",
                                                 dict(ttl_seconds=3600, operations=["toolbox:exec", "toolbox:fs"], ports=[])))
            self.assertEqual(endpoint.url, self.url + prefix + "/toolbox/b/mcp")
            self.assertEqual(endpoint.headers, {"Authorization": "Bearer vmpal_sb_never-log"})
            self.assertEqual(endpoint.recommended_timeout_seconds, 660)
            self.assertTrue(endpoint.expires_at.endswith("Z"))
            self.assertNotRegex(repr(endpoint) + json.dumps(endpoint, default=str), "client-secret|never-log")
            box.mcp_endpoint(ttl_seconds=60, operations=["toolbox:fs"])
            self.assertEqual(self.requests[-1][-1], dict(ttl_seconds=60, operations=["toolbox:fs"], ports=[]))

    def test_invalid_options_before_io(self):
        box = Sandbox("b")
        for options in (dict(ttl_seconds=0), dict(ttl_seconds=3601), dict(ttl_seconds=True),
                        dict(ttl_seconds=1.2), dict(operations=[]), dict(operations=None),
                        dict(operations=["toolbox"]), dict(operations=["toolbox:fs", "toolbox:fs"])):
            with self.assertRaises(SandboxError):
                box.mcp_endpoint(**options)
        with self.assertRaises(SandboxError):
            Sandbox("vm_example").mcp_endpoint()
        os.environ.update(VMPAL_V1_API_URL="", VMPAL_API_KEY="")
        with self.assertRaises(SandboxError):
            Sandbox("b").mcp_endpoint()
        self.assertFalse(self.requests)

    def test_rejects_unsafe_grants(self):
        box = Sandbox("b")
        for self.override in (dict(ports=None), dict(ports=[80]), dict(operations=["toolbox:exec"]),
                              dict(operations=["toolbox:fs", "toolbox:exec"]), dict(token_type="Basic"),
                              dict(access_token="vmpal_sk_never-log"), dict(access_token="vmpal_sb_never-log\r\nx: bad"),
                              dict(expires_at="bad"), dict(expires_at=expires(-1)), dict(expires_at=expires(3600))):
            with self.assertRaises(SandboxError) as caught:
                box.mcp_endpoint(ttl_seconds=60, operations=["toolbox:fs"])
            self.assertNotIn("never-log", str(caught.exception))

    def test_desktop_and_live_view(self):
        for prefix in ("", "/v1/sandbox"):
            base = self.url + prefix
            os.environ.update(VMPAL_V1_API_URL=base, VMPAL_API_KEY="client-secret")
            box = Sandbox(CLONE)
            os.environ.update(VMPAL_V1_API_URL=self.url + "/wrong", VMPAL_API_KEY="different")
            path = prefix + "/sandboxes/" + CLONE
            endpoint = box.mcp_endpoint()
            self.assertEqual(endpoint.url, base + "/toolbox/" + CLONE + "/mcp")
            self.assertEqual(endpoint.headers, {"Authorization": "Bearer vmpal_sb_never-log"})
            self.assertEqual(self.requests[-1], ("POST", path + "/desktop-token",
                             dict(ttl_seconds=3600, operations=["desktop:view", "desktop:input"])))
            box.mcp_endpoint(ttl_seconds=60, operations=["desktop:view"])
            self.assertEqual(self.requests[-1][-1], dict(ttl_seconds=60, operations=["desktop:view"]))
            link = box.live_view()
            self.assertIsInstance(link, LiveView)
            self.assertEqual(self.requests[-1], ("POST", path + "/desktop-token",
                             dict(ttl_seconds=600, operations=["live:view"])))
            self.assertEqual(link.url, base + "/live#" + CLONE + "/vmpal_sb_never-log")
            self.assertTrue(link.expires_at.endswith("Z"))
            self.assertNotRegex(repr(link) + json.dumps(link, default=str), "client-secret|never-log")
            box.live_view(ttl_seconds=90, control=True)
            self.assertEqual(self.requests[-1][-1], dict(ttl_seconds=90, operations=["live:view", "live:control"]))
            box.rotate_signing_key()
            self.assertEqual(self.requests[-1], ("POST", path + "/signing-key/rotate", {}))

    def test_desktop_rejects_invalid_requests(self):
        box = Sandbox(CLONE)
        for operations in (["desktop:input"], ["toolbox:fs"], ["live:view"], ["desktop:view"] * 2, [], (), None):
            with self.assertRaises(SandboxError):
                box.mcp_endpoint(operations=operations)
        for options in (dict(ttl_seconds=0), dict(ttl_seconds=True), dict(ttl_seconds=3601),
                        dict(ttl_seconds=3.2), dict(control=1), dict(control="false")):
            with self.assertRaises(SandboxError):
                box.live_view(**options)
        with self.assertRaises(SandboxError):
            box.create_access_token()
        with self.assertRaises(SandboxError):
            Sandbox("b").live_view()
        os.environ.update(VMPAL_V1_API_URL="http://example.invalid")
        with self.assertRaisesRegex(SandboxError, "HTTPS"):
            Sandbox(CLONE).live_view()
        os.environ.update(VMPAL_V1_API_URL="", VMPAL_API_KEY="")
        with self.assertRaises(SandboxError):
            Sandbox(CLONE).live_view()
        self.assertFalse(self.requests)

    def test_desktop_rejects_elevated_grants(self):
        box = Sandbox(CLONE)
        for self.override in (dict(ports=None), dict(ports=[80]), dict(operations=["live:view", "live:control"]),
                              dict(operations=["desktop:view"]), dict(access_token="vmpal_sb_bad?query"),
                              dict(expires_at=expires(3600))):
            with self.assertRaises(SandboxError) as caught:
                box.live_view()
            self.assertNotIn("never-log", str(caught.exception))
        self.override = dict(operations=["desktop:view", "desktop:input"])
        with self.assertRaises(SandboxError):
            box.mcp_endpoint(operations=["desktop:view"])
