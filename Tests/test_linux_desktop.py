"""Linux desktop lifecycle, Computer Use and delegated links on both keyed routes."""
import contextlib
import json
import unittest
from datetime import datetime, timedelta, timezone

from libraries import Server, scratch
from vmpal import DesktopStatus, SandboxClient, SandboxError


class LinuxDesktopTests(unittest.TestCase):
    def test_linux_desktop(self):
        for prefix in ("", "/v1/sandbox"):
            with self.subTest(prefix=prefix), contextlib.ExitStack() as stack:
                identifier = "abcdef012345"
                route = prefix + "/sandboxes/" + identifier
                requests = []

                def handle(req, _):
                    if req.command == "GET" and req.path == route:
                        return 200, {"id": identifier, "status": "running"}
                    body = json.loads(req.body())
                    requests.append((req.path, body))
                    if req.path == route + "/computer":
                        if body["action"] == "press":
                            return 200, {"ok": True}
                        return 200, dict(running=body["action"] == "startDesktop", display=":99", width=1280, height=800)
                    if req.path in (route + "/access-token", route + "/desktop-token"):
                        return 201, dict(token_type="Bearer", access_token="vmpal_sb_private", ports=[],
                                         operations=body["operations"],
                                         expires_at=(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat())
                    return 404, {}

                server = Server(stack.enter_context(scratch()), handle, key="test")
                stack.callback(server.stop)
                url = server.asked()[1]["url"].removesuffix("/v1") + prefix
                box = SandboxClient(url=url, api_key=server.key).connect(identifier)
                self.assertFalse(box.desktop_status().running)
                self.assertEqual(box.start_desktop(), DesktopStatus(True, ":99", 1280, 800))
                box.computer.press("Enter")
                self.assertTrue(requests[-1][1]["session"])
                self.assertEqual(box.live_view().url, url + "/live#" + identifier + "/vmpal_sb_private")
                self.assertEqual(requests[-1][0], route + "/desktop-token")
                box.mcp_endpoint(operations=["desktop:view"])
                self.assertEqual(requests[-1][0], route + "/desktop-token")
                box.mcp_endpoint()
                self.assertEqual(requests[-1][0], route + "/access-token")
                with self.assertRaises(SandboxError):
                    box.mcp_endpoint(operations=["desktop:view", "toolbox:exec"])
                self.assertFalse(box.stop_desktop().running)


if __name__ == "__main__":
    unittest.main()
