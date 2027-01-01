"""Git client tests using only a loopback toolbox stub."""

import json
import unittest
from contextlib import ExitStack
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import GitCommit, GitCommitResult, Sandbox, SandboxError
from vmpal._client import Client
from vmpal._git import GitFileStatus, GitStatus


class GitTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.server = Server(resources.enter_context(scratch()), self.handle, key="fake-git-client")
        resources.callback(self.server.stop)
        url = self.server.asked()[1]["url"].removesuffix("/v1")
        self.client = Client("", (url + "/v1/sandbox", self.server.key, True))
        self.git = Sandbox("box", _bound=self.client).git
        self.calls = []

    def handle(self, request, call):
        if call == "GET /sandbox/toolbox/box/git/status":
            self.calls.append(parse_qs(urlsplit(request.path).query))
            return 200, {"currentBranch": "main", "ahead": 2, "behind": 0, "branchPublished": True,
                         "fileStatus": [{"name": "new", "staging": "?", "worktree": "?", "extra": ""}]}
        if call in ("POST /sandbox/toolbox/box/git/init", "POST /sandbox/toolbox/box/git/clone"):
            self.calls.append(json.loads(request.body()))
            return 201, b""
        return 400, {"message": "unexpected request"}

    def test_sandbox_git(self):
        self.git.init("original")
        self.git.clone("original", "copy", branch="main", depth=1)
        self.git.clone("https://example.org/repo", path="other", commit_id="01234567")
        status = self.git.status("copy")
        self.assertEqual(status, GitStatus("main", True, 2, 0, [GitFileStatus("new", "?", "?", "")]))
        self.assertEqual(self.calls, [
            {"path": "/workspace/original"},
            {"url": "/workspace/original", "path": "/workspace/copy", "branch": "main", "depth": 1},
            {"url": "https://example.org/repo", "path": "/workspace/other", "commit_id": "01234567"},
            {"path": ["/workspace/copy"]},
        ])

    def test_add_commit_and_history_use_the_bound_endpoint(self):
        author, email, message = "Dev User", "dev@example.org", "Fix setup\n\nKeep paths unchanged."
        latest = {"hash": "a" * 40, "author": author, "email": email,
                  "timestamp": "2027-01-01T03:12:40+07:00", "message": "Fix setup"}
        previous = {**latest, "hash": "b" * 64, "message": "Initial commit"}

        def reply(request, route):
            route = route.replace(" /sandbox/", " /", 1)
            if route == "POST /toolbox/box/git/add":
                self.calls.append(json.loads(request.body()))
                return 200, b""
            if route == "POST /toolbox/box/git/commit":
                self.calls.append(json.loads(request.body()))
                return 200, {"hash": latest["hash"]}
            if route == "GET /toolbox/box/git/history":
                self.calls.append(parse_qs(urlsplit(request.path).query))
                return 200, [latest, previous]
            return 400, {"message": "unexpected request"}

        self.server.handle = reply
        for prefix in ("", "/v1/sandbox"):
            with self.subTest(prefix=prefix):
                url = self.server.asked()[1]["url"].removesuffix("/v1") + prefix
                git = Sandbox("box", _bound=Client("", (url, self.server.key, True))).git
                with mock.patch.object(Client, "current", side_effect=AssertionError("changed client")):
                    git.add("my repo", ("docs/one file.md", "-name"))
                    git.add("my repo", ["."])
                    result = git.commit("my repo", message, author=author, email=email, allow_empty=True)
                    self.assertEqual(result, GitCommitResult(latest["hash"]))
                    self.assertEqual(git.history("my repo"), [GitCommit(**latest), GitCommit(**previous)])
                root = prefix + "/toolbox/box/git/"
                self.assertEqual(self.server.requests[-4:], ["POST " + root + "add", "POST " + root + "add",
                                                            "POST " + root + "commit", "GET " + root + "history"])
                self.assertEqual(self.calls[-4:], [
                    {"path": "/workspace/my repo", "files": ["docs/one file.md", "-name"]},
                    {"path": "/workspace/my repo", "files": ["."]},
                    {"path": "/workspace/my repo", "message": message, "author": author, "email": email, "allow_empty": True},
                    {"path": ["/workspace/my repo"]},
                ])

    def test_commit_disconnect_never_replays(self):
        def drop(request, _):
            self.calls.append(json.loads(request.body()))
            request.close_connection = True

        self.server.handle = drop
        with self.assertRaises(SandboxError):
            self.git.commit(".", "Save", author="Dev", email="dev@example.org")
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.calls[0]["allow_empty"])

    def test_invalid_commit_responses(self):
        for answer in ({}, {"hash": "short"}, [], {"hash": 5}):
            self.server.handle = lambda request, _: (200, answer) if request.body() else None
            with self.assertRaises(SandboxError):
                self.git.commit(".", "Save", author="Dev", email="dev@example.org")
        for answer in ({}, [None], [{"hash": "f" * 40}], [{"hash": "f" * 40, "author": 42}]):
            self.server.handle = lambda *_: (200, answer)
            with self.assertRaises(SandboxError):
                self.git.history(".")
        self.server.handle = lambda *_: (200, [])
        self.assertEqual(self.git.history("."), [])

    def test_new_methods_validate_before_sending(self):
        for files in ([], "file", b"file", [None], [""], ["../other"], ["x/../other"], ["/root"], [":(top)"],
                      ["bad\0file"], ["bad\nfile"]):
            with self.assertRaises(SandboxError):
                self.git.add(".", files)
        valid = {"message": "Test", "author": "Test User", "email": "test@example.org"}
        for wrong in ({"message": " "}, {"message": "bad\0"}, {"email": ""}, {"email": "bad\nemail"},
                      {"author": None}, {"author": "bad<name>"}, {"allow_empty": 1},
                      {"message": "\ud800"}, {"email": "\udc00"}):
            with self.assertRaises(SandboxError):
                self.git.commit(".", **{**valid, **wrong})
        with self.assertRaises(SandboxError):
            self.git.history("../bad")
        for box in (Sandbox("vm_box", _bound=self.client), Sandbox("box", _bound=Client("/unused"))):
            self.assertRaisesRegex(SandboxError, "Linux image", box.git.add, ".", ["."])
            self.assertRaisesRegex(SandboxError, "Linux image", box.git.commit, ".", **valid)
            self.assertRaisesRegex(SandboxError, "Linux image", box.git.history, ".")
        self.assertFalse(self.server.requests)

    def test_input_errors(self):
        self.assertRaises(SandboxError, self.git.init, "../bad")
        self.assertRaises(SandboxError, self.git.clone, "source", "../copy")
        self.assertRaises(SandboxError, self.git.clone, "source", "copy", depth=-1)
        self.assertRaises(SandboxError, self.git.clone, "source", "copy", branch="main", commit_id="abcd")
        self.assertRaises(SandboxError, self.git.clone, "https://user:fake@example.org/repo", "copy")
        for box in (Sandbox("vm_box", _bound=self.client), Sandbox("box", _bound=Client("/unused"))):
            self.assertRaisesRegex(SandboxError, "Linux image", box.git.status, ".")
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
