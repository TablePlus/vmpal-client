"""Local Settings and Fleet endpoints must receive identical toolbox requests."""

import json
import unittest
from contextlib import ExitStack
from urllib.parse import parse_qsl, urlsplit

from libraries import Server, scratch
from vmpal import Sandbox, SandboxError
from vmpal._client import Client


class ToolboxExtensions(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.server = Server(resources.enter_context(scratch()), self.reply, key="test-key")
        resources.callback(self.server.stop)
        self.base = self.server.asked()[1]["url"].removesuffix("/v1")
        self.calls = {}

    def reply(self, req, call):
        route = call.replace(" /sandbox/", " /", 1).replace("/toolbox/box/", "/")
        data = json.loads(req.body() or b"{}")
        self.calls[route] = data or dict(parse_qsl(urlsplit(req.path).query))
        if route == "POST /sandboxes/box/files/sign":
            return 200, {**data, "signature": "private_sig", "url": "https://wrong.invalid/"}
        if route == "POST /files/replace":
            return 200, [{"file": f, "success": not i, "error": "missing" if i else None}
                         for i, f in enumerate(data["files"])]
        if route == "DELETE /git/branches":
            return 204, b""
        return 200, {
            "GET /git/branches": {"branches": ["main"]},
            "GET /git/config": {"value": None},
            "GET /git/remotes": {"remotes": [{"name": "origin", "url": "/r"}]},
            "GET /port": {"ports": [8080]},
            "GET /port/3000/in-use": {"isInUse": False},
        }.get(route, b"")

    def test_git_files_and_listeners(self):
        for prefix in ("", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                self.calls.clear()
                base = self.base + prefix
                box = Sandbox("box", _bound=Client("", (base, self.server.key)))
                git = box.git
                self.assertEqual(git.list_branches("app"), ["main"])
                git.create_branch("app", "review")
                git.checkout_branch("app", "main")
                git.delete_branch("app", "review", force=True)
                git.add_remote("app", "origin", "/r")
                self.assertEqual(git.list_remotes("app")[0].url, "/r")
                git.pull("app", branch="main")
                git.push("app", set_upstream=True, username="alice", password="fake")
                git.reset("app", files=["README"])
                git.restore("app", ["README"], staged=True, source="HEAD")
                self.assertIsNone(git.get_config("user.name"))
                git.set_config("user.name", "", path="app")
                self.assertEqual(self.calls["POST /git/branches"]["name"], "review")
                self.assertEqual(self.calls["POST /git/checkout"]["branch"], "main")
                self.assertTrue(self.calls["DELETE /git/branches"]["force"])
                self.assertTrue(self.calls["POST /git/push"]["setUpstream"])
                self.assertEqual(self.calls["POST /git/restore"]["source"], "HEAD")
                self.assertEqual(self.calls["POST /git/config"],
                                 {"key": "user.name", "scope": "local", "path": "/workspace/app", "value": ""})
                box.files.chmod("run", mode="0755", group="staff")
                self.assertEqual(self.calls["POST /files/permissions"]["mode"], "0755")
                rows = box.files.replace(["a", "b"], ".*", "")
                self.assertTrue(rows[0].success)
                self.assertEqual(rows[1].error, "missing")
                self.assertEqual(self.calls["POST /files/replace"]["newValue"], "")
                for method, operation, sign in (("POST", "upload", box.files.presigned_upload_url),
                                                ("GET", "download", box.files.presigned_download_url)):
                    link = sign("a & b")
                    self.assertEqual(link.method, method)
                    self.assertTrue(link.url.startswith(base + "/toolbox/box/files/" + operation + "?"))
                    self.assertEqual(dict(parse_qsl(urlsplit(link.url).query))["path"], "/workspace/a & b")
                    self.assertNotIn("private_sig", repr(link))
                self.assertEqual(box.ports.list_listening(), [8080])
                self.assertFalse(box.ports.is_in_use(3000))

    def test_invalid_inputs_do_not_reach_server(self):
        client = Client("", (self.base, self.server.key))
        box = Sandbox("box", _bound=client)
        for operation in (lambda: box.git.delete_branch(".", "--all"),
                          lambda: box.git.add_remote(".", "r", "https://user:pass@example.org/project"),
                          lambda: box.git.restore(".", ["../doc"]), lambda: box.git.reset(".", files=[]),
                          lambda: box.git.set_config("user.name", "", scope="local"),
                          lambda: box.files.chmod("script", mode="888"),
                          lambda: box.files.replace(["a", "./a"], "a", ""),
                          lambda: box.files.presigned_upload_url("x", expires_in_seconds=604801),
                          lambda: Sandbox("vm_copy", _bound=client).files.presigned_download_url("x"),
                          lambda: box.ports.is_in_use(True)):
            with self.assertRaises(SandboxError):
                operation()
        self.assertFalse(self.calls)
