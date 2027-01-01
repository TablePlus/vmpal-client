"""Preview authorization, lifetime limits and metrics on both client routes."""

import json
import os
import unittest
from unittest.mock import patch

from libraries import Server, scratch
from vmpal import PreviewEndpoint, Sandbox, SandboxError, SystemMetrics
from vmpal._client import _ENV_PAIRS


class PreviewTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {key: "" for pair in _ENV_PAIRS for key in pair})
        env.start()
        self.addCleanup(env.stop)
        folder = scratch()
        self.server = Server(folder.__enter__(), self.handle, key="test-preview")
        self.addCleanup(folder.__exit__, None, None, None)
        self.addCleanup(self.server.stop)
        self.requests = []
        self.url = self.server.asked()[1]["url"].removesuffix("/v1")

    def handle(self, request, call):
        call = call.replace(" /sandbox/", " /", 1)
        body = json.loads(request.body() or b"null")
        self.requests.append((call, body))
        endpoint = {"port": 3000, "url": "https://preview.example", "public": False, "created_at": "now"}
        path = "/sandboxes/abc/ports/3000"
        if call == "GET /toolbox/abc/system/metrics":
            return 200, {"timestamp": "now", "cpuCount": 2, "cpuUtilization": 0.5, "memoryUsageBytes": 3,
                         "memoryTotalBytes": 4, "diskUsageBytes": 5, "diskTotalBytes": 6}
        if call == "GET /sandboxes/abc/ports":
            return 200, {"ports": [endpoint]}
        if call == "GET " + path:
            return 200, endpoint
        if call == "PUT " + path:
            return 200, {**endpoint, "public": body.get("public")}
        if call == "POST " + path + "/preview-url":
            return 200, {"url": endpoint["url"], "token": "secret"}
        if call == "POST " + path + "/signed-preview-urls":
            return 200, {"url": "https://signed.example", "token": "secret", "expires_at": "later"}
        if call in ("DELETE " + path, "POST /sandboxes/abc/signed-preview-urls/revoke"):
            return 204, b""
        return 404, {"message": "unknown preview route"}

    def test_routes_keep_the_original_client(self):
        for prefix in ("", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                os.environ.update(VMPAL_V1_API_URL=self.url + prefix, VMPAL_API_KEY=self.server.key)
                box = Sandbox("abc")
                os.environ["VMPAL_API_KEY"] = "other"
                self.assertEqual(box.metrics(), SystemMetrics("now", 2, .5, 3, 4, 5, 6))
                self.assertEqual(self.server.requests[-1], "GET " + prefix + "/toolbox/abc/system/metrics")
                ports = box.ports
                self.assertTrue(ports.expose(3000, public=True).public)
                private = ports.expose(3000)
                self.assertEqual(private, PreviewEndpoint(3000, "https://preview.example", False, "now"))
                self.assertEqual(self.requests[-1][1], {"public": False})
                self.assertEqual(ports.list(), [private])
                self.assertEqual(ports.get(3000), private)
                link = ports.preview_link(3000)
                self.assertEqual(link.token, "secret")
                self.assertNotIn("secret", repr(link))
                signed = ports.signed_preview_link(3000)
                self.assertEqual((signed.url, signed.expires_at), ("https://signed.example", "later"))
                self.assertNotIn(signed.url, repr(signed))
                self.assertNotIn("secret", repr(signed))
                self.assertEqual(self.requests[-1][1], {"expires_in_seconds": 60})
                ports.signed_preview_link(3000, expires_in_seconds=604800)
                self.assertEqual(self.requests[-1][1], {"expires_in_seconds": 604800})
                ports.revoke_signed_preview_links()
                ports.unexpose(3000)
                self.assertEqual(self.requests[-2:], [("POST /sandboxes/abc/signed-preview-urls/revoke", None),
                                                     ("DELETE /sandboxes/abc/ports/3000", None)])

    def test_invalid_arguments_are_rejected_before_sending(self):
        os.environ.update(VMPAL_V1_API_URL=self.url, VMPAL_API_KEY=self.server.key)
        ports = Sandbox("abc").ports
        for value in (True, -1, 0, 65536, 1.1, "80"):
            with self.assertRaises(SandboxError):
                ports.preview_link(value)
        for value in (True, 0, 604801, 1.1, "15"):
            with self.assertRaises(SandboxError):
                ports.signed_preview_link(3000, expires_in_seconds=value)
        with self.assertRaises(SandboxError):
            ports.expose(3000, public="false")
        self.assertEqual(self.server.requests, [])

    def test_no_native_or_vm_fallback(self):
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.server.path
        native = Sandbox("abc")
        os.environ.update(VMPAL_V1_API_URL=self.url, VMPAL_API_KEY=self.server.key)
        for box in (native, Sandbox("vm_abc")):
            for action in (box.metrics, box.ports.list, box.ports.revoke_signed_preview_links,
                           lambda: box.ports.expose(3000)):
                with self.assertRaisesRegex(SandboxError, "Linux image"):
                    action()
        self.assertEqual(self.server.requests, [])


if __name__ == "__main__":
    unittest.main()
