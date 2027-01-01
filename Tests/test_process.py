"""Run with PYTHONPATH=Python/src python3 Tests/test_process.py."""

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from vmpal import ProcessHandle, Sandbox, SandboxError, ShellSession
from vmpal._client import Client

BASE = "/toolbox/box/processes"
PROC = {"id": "p", "kind": "exec", "state": "terminal", "reason": "exited", "exitCode": 0, "tag": "build"}
TTY = {"id": "t", "kind": "pty", "state": "running", "terminal": {"cols": 80, "rows": 24}}
SESSION = {"id": "s", "kind": "session", "state": "running"}
PAGE = {"frames": [{"cursor": "6", "channel": "stdout", "data": "hello", "timestamp": 1234}],
        "nextCursor": "6", "firstAvailableCursor": "5", "eof": True}


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.client = Client("", ("http://127.0.0.1:1/v1/sandbox", "fake-key"))
        self.box = Sandbox("box", _bound=self.client)

    def test_process_lifecycle(self):
        replies = [{"id": "p"}, {}, {}, {"items": [PROC]}, PROC, SandboxError("expired", 409), PAGE.copy(),
                   {"frames": [], "eof": False, "nextCursor": "6"}, {}, {"processIds": ["p"]}, {}]
        with patch.object(Client, "call", side_effect=replies) as call:
            job = self.box.process.start(["cat"], stdin="open", tag="build", cwd="app", timeout=1.5)
            self.assertIsInstance(job, ProcessHandle)
            job.write_stdin(bytes([0, 255]))
            job.close_stdin()
            self.assertEqual(self.box.process.list(tag="build")[0].id, job.id)
            self.assertEqual(self.box.process.get(job.id).exit_code, 0)
            job = self.box.process.connect(job.id)
            page = job.logs("3", limit=1)
            self.assertTrue(page.truncated_head)
            self.assertEqual(page.frames[0].timestamp, 1234)
            self.assertEqual(job.logs(page.next_cursor).frames, [])
            job.kill("TERM", escalate_after=1.5, escalate_to="KILL")
            self.assertEqual(self.box.process.kill_all("build", timeout=1), ["p"])
            job.delete()
        calls = call.call_args_list
        self.assertEqual(calls[0].kwargs["body"], {"kind": "exec", "argv": ["cat"], "stdin": "open",
                                                  "tag": "build", "cwd": "/workspace/app", "timeoutMs": 1500,
                                                  "keepLogs": "on_exit_ttl"})
        self.assertEqual(calls[1].kwargs["body"], {"data": "AP8=", "encoding": "base64"})
        self.assertEqual(calls[2].kwargs["body"], {"eof": True})
        self.assertEqual(calls[3].args, ("GET", BASE, {"tag": "build"}))
        self.assertEqual([c.args[2]["cursor"] for c in calls[5:8]], ["3", "0", "6"])
        self.assertEqual(calls[5].args[2]["limit"], 1)
        self.assertEqual(calls[8].kwargs["body"], {"signal": "TERM", "escalateAfterMs": 1500, "escalateTo": "KILL"})
        self.assertEqual(calls[9].args, ("POST", BASE + ":kill"))
        self.assertEqual(calls[9].kwargs["body"], {"tag": "build", "timeoutMs": 1000})
        self.assertEqual(calls[10].args, ("DELETE", BASE + "/p"))
        self.assertFalse(any(c.kwargs.get("again") for c in calls if c.args[0] != "GET"))

    def test_session_wait_reuses_reader_and_existing_session(self):
        with patch.object(Client, "call", side_effect=[{"id": "s"}, PROC, PAGE, PROC, SESSION, SESSION, {}]) as call:
            shell = self.box.process.create_session(cwd="app", env={"HELLO": "hello"})
            self.assertIsInstance(shell, ShellSession)
            result = self.box.process.connect_session(shell.id).run('printf "$HELLO"')
            self.assertTrue(result.ok)
            self.assertEqual(result.stdout, "hello")
            self.assertEqual(shell.get().state, "running")
            shell.delete()
        calls = call.call_args_list
        self.assertEqual(calls[0].kwargs["body"]["kind"], "session")
        self.assertEqual(calls[1].kwargs["body"], {"kind": "exec", "sessionId": "s", "shellCommand": 'printf "$HELLO"',
                                                  "stdin": "closed", "keepLogs": "on_exit_ttl", "timeoutMs": 0})
        self.assertEqual([c.args[1] for c in calls], [BASE, BASE, BASE + "/p/logs", BASE + "/p"] + [BASE + "/s"] * 3)

    def test_get_delete_shell_session_by_id(self):
        with patch.object(Client, "call", side_effect=[SESSION, SESSION, {}, PROC, TTY]) as call:
            self.assertEqual(self.box.process.connect_session("s").get().id, "s")
            self.box.process.connect_session("s").delete()
            with self.assertRaisesRegex(SandboxError, "not a shell session"):
                self.box.process.connect_session("p").get()
            with self.assertRaisesRegex(SandboxError, "not a shell session"):
                self.box.process.connect_session("t").delete()
        self.assertEqual([c.args for c in call.call_args_list], [("GET", BASE + "/s"), ("GET", BASE + "/s"),
                         ("DELETE", BASE + "/s"), ("GET", BASE + "/p"), ("GET", BASE + "/t")])

    def test_terminal_reconnect(self):
        output = {"frames": [{"channel": "pty", "data": "AP8="}], "nextCursor": "4", "eof": False}
        with patch.object(Client, "call", side_effect=[{"items": [TTY]}, TTY, output, TTY, {}, PROC]) as call:
            term = self.box.pty.connect(self.box.pty.list()[0].id, cursor="3")
            self.assertEqual(term.read().data, bytes([0, 255]))
            self.assertEqual(term.cursor, "4")
            self.box.pty.delete(term.id)
            with self.assertRaisesRegex(SandboxError, "not a terminal"):
                self.box.pty.delete("p")
        calls = call.call_args_list
        self.assertEqual(calls[0].args[2], {"kind": "pty"})
        self.assertEqual(calls[2].args[2]["cursor"], "3")
        self.assertEqual(calls[4].args, ("DELETE", BASE + "/t"))
        self.assertEqual(len(calls), 6)

    def test_rejected_before_sending(self):
        with patch.object(Client, "call") as call:
            for box in [Sandbox("vm_a", _bound=self.client), Sandbox("box", _bound=Client(""))]:
                with self.assertRaisesRegex(SandboxError, "Settings or Fleet"):
                    box.process.list()
            for operation in [lambda: self.box.process.connect("../p"), lambda: self.box.process.kill_all(""),
                              lambda: self.box.process.start(["cat"], stdin="hello"),
                              lambda: self.box.process.connect("p").logs("-1"), lambda: self.box.pty.connect("p", cursor="x")]:
                with self.assertRaises(SandboxError):
                    operation()
            call.assert_not_called()


class ProcessStreamTests(unittest.TestCase):
    def service(self, reply, prefix=""):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                url = urlsplit(self.path)
                requests.append((url.path, self.headers["Authorization"], parse_qs(url.query)))
                reply(self, len(requests))

            def start(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

            def chunk(self, data):
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        client = Client("", (f"http://127.0.0.1:{server.server_port}{prefix}", "test-key"))
        return Sandbox("box", _bound=client).process.connect("p"), requests

    def test_stream_resume(self):
        frame = b'event: log\r\nid: 6\r\ndata: {"channel":"stdout","cursor":"6",\r\ndata: "data":"AP8=","timestamp":1234}\r\n\r\n'
        for prefix in ("", "/v1/sandbox"):
            received = threading.Event()
            live = []

            def reply(handler, attempt):
                handler.start()
                if attempt == 1:
                    handler.chunk(b': heartbeat\n\nevent: warning\nid: 5\ndata: {"cursor":"5","message":"expired"}\n\n')
                    handler.chunk(frame[:30])
                    handler.chunk(frame[30:])
                    live.append(received.wait(2))
                    handler.chunk(b'event: log\nid: 7\ndata: {')
                    return
                handler.chunk(frame)
                handler.chunk(b'event: log\nid: 7\ndata: {"channel":"stderr","cursor":"7","data":"' +
                              b'a' * 87000 + b'","timestamp":1250}\n\n')
                handler.chunk(b'event: state\nid: 7\ndata: {"cursor":"7","id":"p","kind":"exec","state":"terminal","exitCode":0}\n\n'
                              b'event: eof\nid: 7\ndata: {"cursor":"7"}\n\n')

            job, requests = self.service(reply, prefix)
            with job.stream_logs("2", encoding="base64") as stream:
                self.assertEqual(next(stream).message, "expired")
                self.assertEqual(next(stream).frame.data, "AP8=")
                received.set()
                log, state, end = list(stream)
            self.assertEqual(live, [True])
            self.assertEqual((log.frame.channel, len(log.frame.data)), ("stderr", 87000))
            self.assertEqual(state.state.exit_code, 0)
            self.assertEqual((end.type, end.cursor), ("eof", "7"))
            self.assertEqual(requests, [(prefix + BASE + "/p/logs", "Bearer test-key",
                                         {"cursor": [c], "encoding": ["base64"], "follow": ["true"]}) for c in ("2", "6")])

    def test_close_stream_interrupts_blocked_reader(self):
        connected = threading.Event()
        disconnected = threading.Event()

        def reply(handler, attempt):
            handler.start()
            handler.chunk(b": heartbeat\n\n")
            connected.set()
            handler.connection.settimeout(3)
            try:
                if not handler.rfile.read(1):
                    disconnected.set()
            except ConnectionResetError:
                disconnected.set()

        job, requests = self.service(reply)
        with job.stream_logs() as stream:
            results = []
            reader = threading.Thread(target=lambda: results.append(list(stream)))
            reader.start()
            self.assertTrue(connected.wait(2))
            stream.close()
            reader.join(2)
            self.assertEqual(results, [[]])
            self.assertTrue(disconnected.wait(2))
            self.assertEqual(len(requests), 1)

    def test_failures_and_reconnect_limit(self):
        for status, body, attempts in [(401, b"", 1), (503, b"", 3), (200, b": beat\n\n", 3),
                                       (200, b'event: error\ndata: {"message":"denied"}\n\n', 1),
                                       (200, b'event: log\nid: 1\ndata: invalid\n\n', 1)]:
            def reply(handler, attempt):
                if status != 200:
                    handler.send_error(status)
                else:
                    handler.start()
                    handler.chunk(body)

            job, requests = self.service(reply)
            with self.assertRaises(SandboxError):
                list(job.stream_logs())
            self.assertEqual(len(requests), attempts)


if __name__ == "__main__":
    unittest.main()
