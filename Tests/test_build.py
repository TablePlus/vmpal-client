"""Build and create against a disposable Unix socket and loopback test server."""

import io
import json
import os
import socket
import tarfile
import threading
import time
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import BuildResult, Sandbox, SandboxClient, SandboxError
from vmpal._client import _ENV_PAIRS

IMAGE = "sha256:" + "af" * 32
DOCKERFILE = "FROM scratch\nCOPY entry /test\n"
KEY = "vmpal_sk_test_never_forward"


@unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name != "nt", "requires Unix sockets")
class BuildTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for pair in _ENV_PAIRS:
            for name in pair:
                os.environ.pop(name, None)
        folder = scratch()
        self.addCleanup(folder.__exit__, None, None, None)
        self.created = []
        self.server = Server(folder.__enter__(), self.create, key=KEY)
        self.addCleanup(self.server.stop)
        os.environ["VMPAL_SANDBOX_SOCKET"] = self.server.path
        self.settings = self.server.asked()[1]["url"].removesuffix("/v1")
        self.calls = []
        self.commit = "vmpal"
        self.status = 200
        self.events = [{"stream": "step 1\n"}, {"aux": {"ID": IMAGE}}, {"stream": "done\n"}]
        self.gate = None
        self.drop = False
        test = self

        class Engine(self.server.engine.RequestHandlerClass):
            verified = False

            def do_GET(self):
                test.calls.append((self.command, self.path, self.headers, None))
                self.verified = self.path == "/version"
                self.reply(200, {"GitCommit": test.commit})

            def do_POST(self):
                if self.path == "/_vmpal/sandbox-api":
                    return super().do_POST()
                test.calls.append((self.command, self.path, self.headers, self.body()))
                if not self.verified:
                    return self.reply(403, {})
                if test.drop:
                    self.close_connection = True
                    return
                if test.status != 200:
                    return self.reply(test.status, {"message": KEY})
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for index, item in enumerate(test.events):
                    line = item if isinstance(item, bytes) else json.dumps(item, ensure_ascii=False).encode() + b"\n"
                    for chunk in (line[:4], line[4:]):
                        if chunk:
                            self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                    if index == 0 and test.gate and not test.gate.wait(1):
                        return
                self.wfile.write(b"0\r\n\r\n")

        self.server.engine.RequestHandlerClass = Engine
        Sandbox.clear_builds()
        self.addCleanup(Sandbox.clear_builds)

    def create(self, request, call):
        if call == "POST /sandboxes":
            self.created.append(json.loads(request.body()))
            return 201, {"id": "box", "state": "ready", "status": "running"}
        return 404, {}

    def test_build_tar_stream_history(self):
        self.gate = threading.Event()
        log = []

        def progress(text):
            log.append(text)
            self.gate.set()  # The server waits for this before sending the ID.

        files = {"entry": b"\x00\xff", "a/café": "héllo", "é" * 50: b""}
        result = Sandbox.build_image(DOCKERFILE, files=files, platform="linux/arm64", on_log=progress)
        self.assertIsInstance(result, BuildResult)
        self.assertEqual(result.image_id, IMAGE)
        self.assertEqual((result.status, result.logs, result.truncated), ("ready", "step 1\ndone\n", False))
        self.assertEqual(log, ["step 1\n", "done\n"])
        self.assertTrue(result.id and result.duration_ms >= 0)
        self.assertIsNotNone(datetime.fromisoformat(result.started_at.replace("Z", "+00:00")).tzinfo)
        self.assertNotIn("step 1", repr(result))
        with self.assertRaises(FrozenInstanceError):
            result.id = "changed"
        self.assertEqual(Sandbox.list_builds(IMAGE), [result])
        self.assertEqual(Sandbox.list_builds("sha256:" + "0" * 64), [])
        self.assertEqual(self.calls[0][:2], ("GET", "/version"))
        method, path, headers, data = self.calls[1]
        self.assertEqual((method, urlsplit(path).path, headers["Content-Type"]), ("POST", "/build", "application/x-tar"))
        self.assertEqual(parse_qs(urlsplit(path).query), {"networkmode": ["none"], "platform": ["linux/arm64"]})
        self.assertEqual(data[257:263], b"ustar\0")
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            self.assertEqual(archive.getnames(), ["Dockerfile", *files])
            for item in archive:
                expected = DOCKERFILE if item.name == "Dockerfile" else files[item.name]
                self.assertTrue(item.isfile() and item.mode == 0o644)
                self.assertEqual(archive.extractfile(item).read(), expected.encode() if isinstance(expected, str) else expected)

    def test_create_pins_native_and_settings_even_when_callback_changes_environment(self):
        def change_endpoint(_):
            os.environ.update(VMPAL_SANDBOX_SOCKET="not-the-original.sock",
                              VMPAL_V1_API_URL=self.settings + "/v1/sandbox", VMPAL_API_KEY="wrong")

        box = Sandbox.create_from_build(DOCKERFILE, build_network="internet", on_log=change_endpoint,
                                        keep=True, platform="linux/amd64")
        self.assertEqual(self.created[0]["image"], IMAGE)
        self.assertEqual(self.created[0]["platform"], "linux/amd64")
        self.assertEqual(self.created[0]["network"], "off")
        self.assertEqual(parse_qs(urlsplit(self.calls[1][1]).query)["networkmode"], ["default"])
        self.assertEqual(box.build_logs(), "step 1\ndone\n")
        self.assertEqual(Sandbox("other").build_logs(), "")

        os.environ.update(VMPAL_SANDBOX_SOCKET=self.server.path, VMPAL_V1_API_URL=self.settings, VMPAL_API_KEY=KEY)
        self.events = [{"stream": KEY + "\n"}, {"aux": {"ID": IMAGE}}]
        box = Sandbox.create_from_build(DOCKERFILE, platform="linux/arm64", on_log=change_endpoint)
        self.assertEqual(self.created[1]["image"], IMAGE)
        self.assertEqual(self.created[1]["cpu_arch"], "arm64")
        self.assertNotIn(KEY, box.build_logs())
        for _, _, headers, _ in self.calls:
            self.assertFalse(any(name in headers for name in ("Authorization", "Cookie", "X-Registry-Auth", "X-Registry-Config")))
        self.assertEqual(len(Sandbox.list_builds()), 2)

    def test_explicit_clients_pin_build_socket_and_own_their_history(self):
        first = SandboxClient(url=self.settings, api_key=KEY)
        second = SandboxClient(socket=self.server.path)
        os.environ.update(VMPAL_SANDBOX_SOCKET="missing.sock", VMPAL_V1_API_URL="https://other.invalid", VMPAL_API_KEY="wrong")
        box = first.create_from_build(DOCKERFILE, idempotency_key="build-42")
        self.assertEqual(self.created[0]["idempotency_key"], "build-42")
        self.assertEqual(first.list_builds(), box.list_builds())
        self.assertEqual(first.list_builds()[0].logs, box.build_logs())
        self.assertFalse(second.list_builds())
        other = second.build_image(DOCKERFILE)
        first.clear_builds()
        self.assertEqual(first.list_builds(), [])
        self.assertEqual(second.list_builds(), [other])
        self.assertEqual(Sandbox.list_builds(), [])

    def test_validate_create_keys_before_build_or_request(self):
        local = SandboxClient(socket=self.server.path)
        client = SandboxClient(url=self.settings, api_key=KEY)
        for method in (local.create, local.create_from_build):
            with self.assertRaisesRegex(SandboxError, "Settings or Fleet"):
                method(DOCKERFILE, idempotency_key="unsupported")
        for method in (client.create, client.create_from_build):
            for key in ("", " ", "a b", "a\t", "a\n", "x\0", "a\x7f", "é", 7, "a" * 513):
                with self.assertRaisesRegex(SandboxError, "idempotency_key"):
                    method(DOCKERFILE, idempotency_key=key)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.server.requests, [])
        key = "!~" * 256
        client.create("alpine", idempotency_key=key)
        self.assertEqual(self.created[0]["idempotency_key"], key)

    def test_bad_context_options_and_endpoints_never_connect(self):
        for path in ("", "/absolute", "dir/", "/../", "dir//x", ".", "./name", "a/../b", "C:/x", "A:x", "a\\b",
                     "a\x00b", "\n", "a\x7f", "é" * 51, "DOCKERFILE", "dockerfile/x", "\ud800"):
            with self.subTest(path=path), self.assertRaises(SandboxError):
                Sandbox.build_image(DOCKERFILE, files={path: "bad"})
        for files in ({"a": "a", "a/b": "b"}, {"a/b": "b", "a": "a"}, {"x": None}, {"x": b"x" * (16 << 20)},
                      {str(i): "" for i in range(1025)}):
            with self.assertRaises(SandboxError):
                Sandbox.build_image(DOCKERFILE, files=files)
        for text in ("", "\n ", "a\0b", "\ud800", "é" * (1 << 20)):
            with self.assertRaises(SandboxError):
                Sandbox.build_image(text)
        for opts in (dict(timeout=True), dict(timeout=float("nan")), dict(timeout=0), dict(platform="windows"),
                     dict(network="host"), dict(on_log=False)):
            with self.assertRaises(SandboxError):
                Sandbox.build_image(DOCKERFILE, **opts)
        with mock.patch("sys.platform", "win32"), self.assertRaises(SandboxError):
            Sandbox.build_image(DOCKERFILE)
        for url in ("https://remote.invalid", "https://vmpal.com/v1/sandbox", self.settings + "/v1/sandbox"):
            with mock.patch.dict(os.environ, VMPAL_V1_API_URL=url, VMPAL_API_KEY=KEY), self.assertRaises(SandboxError):
                Sandbox.build_image(DOCKERFILE)
        self.assertEqual(self.calls, [])
        self.assertEqual(Sandbox.list_builds(), [])

    def test_invalid_create_options_do_not_run_dockerfile(self):
        for opts in (dict(netwrok="off"), dict(image="override"), dict(_bound=None), dict(build=None)):
            with self.subTest(opts=opts), self.assertRaises(TypeError):
                Sandbox.create_from_build(DOCKERFILE, **opts)
        for opts in (dict(network="host"), dict(build_network="host"), dict(timeout=0), dict(capacity_retry=-1),
                     dict(persistent=True), dict(secrets=["GITHUB_TOKEN"]), dict(wait="false"), dict(cpus=-1)):
            with self.subTest(opts=opts), self.assertRaises(SandboxError):
                Sandbox.create_from_build(DOCKERFILE, **opts)
        with self.assertRaises(TypeError):
            Sandbox.create("alpine", _bound=None)
        self.assertEqual(self.calls, [])
        self.assertEqual(Sandbox.list_builds(), [])

    def test_wrong_engine_gets_no_context(self):
        self.commit = "docker"
        with self.assertRaises(SandboxError):
            Sandbox.build_image(DOCKERFILE)
        self.assertEqual([request[:2] for request in self.calls], [("GET", "/version")])

    def test_stream_failure_no_create_or_replay(self):
        for events in ([{"error": "bad step"}], [{"aux": {"ID": IMAGE}}, {"errorDetail": {"message": "bad step"}}],
                       [b"invalid\n"], [{"aux": {"ID": "sha256:short"}}], [{"stream": "no ID"}], []):
            self.events = events
            with self.assertRaises(SandboxError):
                Sandbox.create_from_build(DOCKERFILE)
            result = Sandbox.list_builds()[0]
            self.assertEqual((result.status, result.image_id), ("failed", ""))
            if events and isinstance(events[-1], dict) and ("error" in events[-1] or "errorDetail" in events[-1]):
                self.assertIn("bad step", result.logs)
        self.status = 400
        with self.assertRaises(SandboxError) as caught:
            Sandbox.build_image(DOCKERFILE)
        self.assertNotIn(KEY, str(caught.exception))
        self.drop = True
        with self.assertRaises(SandboxError):
            Sandbox.build_image(DOCKERFILE)
        self.assertEqual(len(self.calls), 16)
        self.assertEqual(self.created, [])

    def test_timeout_and_callback_failure_no_retry(self):
        self.gate = threading.Event()
        before = time.monotonic()
        try:
            with self.assertRaises(SandboxError):
                Sandbox.build_image(DOCKERFILE, timeout=0.15)
            self.assertLess(time.monotonic() - before, 0.8)
        finally:
            self.gate.set()

        def abort(_):
            raise RuntimeError("stop")

        with self.assertRaisesRegex(RuntimeError, "stop"):
            Sandbox.build_image(DOCKERFILE, on_log=abort)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual([r.status for r in Sandbox.list_builds()], ["failed", "failed"])

    def test_bounded_history_and_utf8_tail(self):
        text = "é" * 34000 + "!"
        self.events = [{"stream": text}, {"aux": {"ID": IMAGE}}]
        streamed = []
        result = Sandbox.build_image(DOCKERFILE, on_log=streamed.append)
        self.assertTrue(result.truncated)
        self.assertEqual(streamed, [text])
        self.assertEqual(result.logs, "é" * 32767 + "!")
        self.events = [{"aux": {"ID": IMAGE}}]
        builds = [Sandbox.build_image(DOCKERFILE) for _ in range(21)]
        self.assertEqual(Sandbox.list_builds(), builds[-1:0:-1])
        self.assertEqual(len({item.id for item in builds}), 21)
        Sandbox.clear_builds()
        self.assertEqual(Sandbox.list_builds(), [])


if __name__ == "__main__":
    unittest.main()
