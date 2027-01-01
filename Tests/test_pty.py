"""Run with PYTHONPATH=Python/src python3 Tests/test_pty.py."""

import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import PTY, PTYChunk, PTYExit, Sandbox, SandboxError
from vmpal._client import Client


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.client = Client("", ("http://127.0.0.1:1", "fake-key", True))
        self.box = Sandbox("box", _bound=self.client)

    def test_fleet_terminal(self):
        requests = []
        replies = iter([
            (201, {"id": "p", "state": "running"}),
            (200, {"frames": [{"channel": "pty", "data": "JCA="}], "nextCursor": "1", "eof": False}),
            (204, b""), (204, b""), (204, b""), (204, b""),
            (200, {"reason": "timed_out", "exitCode": None, "signal": None}),
            (200, {"state": "running"}),
            (200, {"reason": "signaled", "exitCode": 137, "signal": "SIGKILL"}),
            (409, {"message": "cursor expired"}),
            (200, {"frames": [{"channel": "pty", "data": "AP8="}, {"channel": "pty", "data": "Cg=="}],
                   "nextCursor": "6", "truncatedHead": True, "eof": True}),
        ])

        def handle(request, _):
            url = urlsplit(request.path)
            requests.append((request.command, url.path, parse_qs(url.query), json.loads(request.body() or b"{}")))
            return next(replies)

        with scratch() as folder:
            server = Server(folder, handle, key="original")
            try:
                url = server.asked()[1]["url"] + "/sandbox"
                box = Sandbox("box", _bound=Client("", (url, server.key, True)))
                term = box.start_pty(["sh", "-i"], cols=100, cwd="app", timeout=1.5)
                with patch.dict(os.environ, {"VMPAL_API_KEY": "other", "VMPAL_V1_API_URL": "invalid"}):
                    self.assertIsInstance(term, PTY)
                    self.assertEqual(term.id, "p")
                    self.assertEqual(term.read(), PTYChunk(b"$ ", False, False))
                    term.write(b"\x00\xff\n")
                    term.resize(120, 40)
                    term.write("exit\n")
                    term.cancel()
                    self.assertEqual(term.wait(), PTYExit("signaled", 137, "SIGKILL"))
                    self.assertEqual(term.read(), PTYChunk(b"\x00\xff\n", True, True))
                    self.assertEqual(term.read(), PTYChunk(b"", True, False))
            finally:
                server.stop()
        base = "/v1/sandbox/toolbox/box/processes"
        self.assertEqual(requests[0], ("POST", base, {}, {
            "kind": "pty", "argv": ["sh", "-i"], "stdin": "open", "terminal": {"cols": 100, "rows": 24},
            "cwd": "/workspace/app", "timeoutMs": 1500}))
        self.assertEqual([path.removeprefix(base) for _, path, _, _ in requests[1:]], [
            "/p/logs", "/p/stdin", "/p/resize", "/p/stdin", "/p/signals", "/p/wait", "/p", "/p/wait", "/p/logs", "/p/logs"])
        self.assertEqual([req[3] for req in requests[2:6]], [
            {"encoding": "base64", "data": "AP8K"}, {"cols": 120, "rows": 40},
            {"encoding": "base64", "data": "ZXhpdAo="}, {"signal": "SIGKILL"}])
        self.assertEqual([query["cursor"] for _, _, query, _ in requests if "cursor" in query], [["0"], ["1"], ["0"]])
        self.assertEqual(requests[1][2]["encoding"], ["base64"])

    def test_timeouts_preserve_cursor(self):
        empty = {"frames": [], "nextCursor": "0", "eof": False}
        output = {"frames": [{"channel": "pty", "data": "YQ=="}], "nextCursor": "1", "eof": True}
        with patch.object(Client, "call", side_effect=[{"id": "p"}, empty, output,
                                                       {"reason": "timed_out", "exitCode": None, "signal": None},
                                                       {"state": "terminal", "reason": "timed_out"}]) as call:
            term = self.box.start_pty()
            with self.assertRaises(TimeoutError):
                term.read(timeout=0.02)
            with self.assertRaises(TimeoutError):
                term.wait(timeout=0)
            self.assertEqual(term.read(timeout=1), PTYChunk(b"a", True, False))
            self.assertEqual(term.wait(timeout=1), PTYExit("timed_out", None, None))
            self.assertEqual(call.call_args_list[1].args[2]["cursor"], call.call_args_list[2].args[2]["cursor"])

    def test_invalid_logs_and_process_ids(self):
        logs = {"frames": [{"channel": "pty", "data": "%bad"}], "nextCursor": "1", "eof": True}
        with patch.object(Client, "call", side_effect=[{"id": ".."}, {"id": "p"}, logs, dict(logs, nextCursor="0")]):
            with self.assertRaises(SandboxError):
                self.box.start_pty()
            term = self.box.start_pty()
            with self.assertRaisesRegex(SandboxError, "encoding"):
                term.read()
            with self.assertRaisesRegex(SandboxError, "cursor"):
                term.read()

    def test_invalid_requests_never_reach_server(self):
        with patch.object(Client, "call") as call:
            for options in ({"argv": "sh"}, {"cols": 65536}, {"rows": 0}, {"cols": 2.5},
                            {"timeout": -1}, {"timeout": float("nan")}, {"cwd": "../"}):
                with self.subTest(options=options), self.assertRaises(SandboxError):
                    self.box.start_pty(**options)
            for box in [Sandbox("vm_123", _bound=self.client), Sandbox("box", _bound=Client(""))]:
                with self.assertRaisesRegex(SandboxError, "Settings or Fleet"):
                    box.start_pty()
            call.assert_not_called()

    def test_cancel_only_suppresses_terminal_conflict(self):
        with patch.object(Client, "call", side_effect=[{"id": "p"}, SandboxError("finished", 409), SandboxError("gone", 404)]):
            term = self.box.start_pty()
            term.cancel()
            with self.assertRaisesRegex(SandboxError, "gone"):
                term.cancel()


if __name__ == "__main__":
    unittest.main()
