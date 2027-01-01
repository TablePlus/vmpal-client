"""Run with PYTHONPATH=Python/src python3 Tests/test_code.py."""

import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import CodeError, CodeOutput, CodeResult, CodeSession, Sandbox, SandboxError
from vmpal._client import Client


class CodeTests(unittest.TestCase):
    def setUp(self):
        self.client = Client("", ("http://127.0.0.1:1", "fake-key", True))
        self.box = Sandbox("box", _bound=self.client)

    def test_local_session_and_results(self):
        session = {"id": "ctx_1", "kernel": "typescript", "cwd": "/workspace/src", "active": True,
                   "createdAt": "2027-01-01T00:00:00Z", "kernelProcessId": "k1", "processIds": []}
        display = {"image/png": "YWJj"}
        value = {"text/plain": "2", "application/json": {"result": 2}}
        replies = iter([
            (201, session), (200, {"items": [session]}),
            (201, {"id": "p", "sessionId": "ctx_1"}),
            (200, {"frames": [{"channel": "stdout", "data": "a"},
                              {"channel": "display", "data": json.dumps({"data": display})}],
                   "nextCursor": "2", "eof": False}),
            (200, {"frames": [{"channel": "stdout", "data": "b"}, {"channel": "stderr", "data": "warning"},
                              {"channel": "execute_result", "data": json.dumps({"data": value})}],
                   "nextCursor": "5", "eof": True}),
            (200, {"state": "terminal", "exitCode": 0, "reason": "exited"}),
            (204, b""),
        ])
        requests = []

        def handle(request, _):
            url = urlsplit(request.path)
            requests.append((request.command, url.path, parse_qs(url.query), json.loads(request.body() or b"{}")))
            return next(replies)

        with scratch() as folder:
            server = Server(folder, handle, key="fake")
            try:
                url = server.asked()[1]["url"].removesuffix("/v1")
                box = Sandbox("box", _bound=Client("", (url, server.key, True)))
                session = box.create_code_session(language="typescript", cwd="src", env={"X": "1"})
                self.assertIsInstance(session, CodeSession)
                self.assertEqual(session.kernel_process_id, "k1")
                self.assertEqual(box.list_code_sessions(), [session])
                result = box.run_code("1+1", session_id=session.id, timeout=1.25)
                self.assertIsInstance(result, CodeResult)
                self.assertTrue(result.ok)
                self.assertEqual(result.session_id, "ctx_1")
                self.assertEqual((result.stdout, result.stderr, result.exit_code), ("ab", "warning", 0))
                self.assertEqual(result.outputs, [CodeOutput("display", display), CodeOutput("execute_result", value)])
                self.assertEqual(result.errors, [])
                self.assertFalse(result.truncated)
                box.delete_code_session(session.id)
            finally:
                server.stop()
        self.assertEqual([method + " " + path.removeprefix("/toolbox/box") for method, path, _, _ in requests], [
            "POST /sessions", "GET /sessions", "POST /processes", "GET /processes/p/logs", "GET /processes/p/logs",
            "GET /processes/p", "DELETE /sessions/ctx_1"])
        self.assertEqual(requests[0][3], {"kernel": "typescript", "cwd": "/workspace/src", "env": {"X": "1"}})
        self.assertEqual(requests[2][3], {"kind": "code", "sessionId": "ctx_1", "code": "1+1", "timeoutMs": 1250})
        self.assertEqual(requests[4][2], {"cursor": ["2"], "encoding": ["text"]})

    def test_exception_is_a_result(self):
        error = {"ename": "NameError", "evalue": "undefined", "traceback": ["line 1"]}
        logs = {"frames": [{"channel": "error", "data": json.dumps(error)}], "nextCursor": "8", "truncatedHead": True, "eof": True}
        with patch.object(Client, "call", side_effect=[{"id": "p", "sessionId": "code-python"}, logs,
                                                      {"state": "terminal", "reason": "exited", "exitCode": 1}]) as call:
            result = self.box.run_code("oops")
            self.assertFalse(result.ok)
            self.assertTrue(result.truncated)
            self.assertEqual(result.errors, [CodeError("NameError", "undefined", ["line 1"])])
            self.assertEqual(result.session_id, "code-python")
            self.assertEqual(call.call_args_list[0].kwargs["body"], {
                "kind": "code", "language": "python", "code": "oops", "timeoutMs": 600_000})
            self.assertNotIn("undefined", repr(result))

    def test_invalid_logs_interrupt_only_current_run(self):
        initial = {"id": "p", "sessionId": "code-python"}
        logs = {"frames": [{"channel": "display", "data": "private content"}], "nextCursor": "1", "eof": True}
        with patch.object(Client, "call", side_effect=[initial, logs, SandboxError("already done", 409)]) as call:
            with self.assertRaisesRegex(SandboxError, "^Invalid interpreter event\\.$"):
                self.box.run_code("private source")
            call.assert_called_with("POST", "/toolbox/box/processes/p/signals", body={"signal": "SIGINT"}, timeout=3)

    def test_keyboard_interrupt_stops_evaluation(self):
        initial = {"id": "p", "sessionId": "ctx_a"}
        with patch.object(Client, "call", side_effect=[initial, KeyboardInterrupt(), {}]) as call:
            with self.assertRaises(KeyboardInterrupt):
                self.box.run_code("while True: pass", session_id="ctx_a")
            call.assert_called_with("POST", "/toolbox/box/processes/p/signals", body={"signal": "SIGINT"}, timeout=3)

    def test_invalid_requests_never_reach_server(self):
        with patch.object(Client, "call") as call:
            for options in ({"language": "ruby"}, {"cwd": "../"}, {"session_id": ""}, {"timeout": -1}):
                with self.subTest(options=options), self.assertRaises(SandboxError):
                    self.box.run_code("1", **options)
            with self.assertRaises(SandboxError):
                self.box.delete_code_session("..")
            for box in [Sandbox("vm_123", _bound=self.client), Sandbox("box", _bound=Client(""))]:
                with self.assertRaisesRegex(SandboxError, "Settings or Fleet"):
                    box.run_code("1")
                with self.assertRaisesRegex(SandboxError, "Settings or Fleet"):
                    box.create_code_session()
            call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
