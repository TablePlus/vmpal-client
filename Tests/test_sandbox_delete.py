"""A keyed sandbox can retain its volume after DELETE has been accepted."""

import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from libraries import Server, scratch
from vmpal import Sandbox, SandboxError
from vmpal._client import Client


class SandboxDeleteTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.replies = []
        folder = scratch()
        path = folder.__enter__()
        self.addCleanup(folder.__exit__, None, None, None)
        self.server = Server(path, self.handle)
        self.addCleanup(self.server.stop)
        self.url = self.server.asked()[1]["url"].removesuffix("/v1")

    def handle(self, request, route):
        self.calls.append((route, parse_qs(urlsplit(request.path).query)))
        return self.replies.pop(0) if self.replies else (400, {"message": "Unexpected request"})

    def box(self, prefix="", name="box"):
        return Sandbox(name, _bound=Client("", (self.url + prefix, self.server.key)))

    def test_waits_through_deleting_before_volume_reuse(self):
        for prefix, name in [("", "box"), ("/v1/sandbox", "vm_box")]:
            with self.subTest(prefix=prefix):
                pending = dict(id=name, status="deleting", state="deleted")
                self.replies = [(202, pending), (200, pending), (200, dict(id=name, status="deleted"))]
                with self.box(prefix, name):
                    pass
                path = prefix + "/sandboxes/" + name
                self.assertEqual(self.server.requests[-3:], ["DELETE " + path, "GET " + path, "GET " + path])
                for _, query in self.calls[-2:]:
                    self.assertEqual(query["wait"], ["deleted"])
                    self.assertTrue(0 < int(query["timeout_ms"][0]) <= 25000)

    def test_already_gone_or_synchronous_does_not_poll(self):
        for code in (200, 204, 404, 410):
            self.replies = [(code, b"")]
            self.box().delete()
        self.assertEqual(self.server.requests, ["DELETE /sandboxes/box"] * 4)

    def test_native_delete_always_closes_the_hold(self):
        client = Client(self.server.path)
        hold = mock.Mock()
        self.replies = [(200, {"id": "box", "state": "deleted"})]
        Sandbox("box", _bound=client, _hold=hold).delete()
        hold.close.assert_called_once()
        self.assertEqual(self.server.requests, ["discovery", "DELETE /v1/sandboxes/box"])
        hold.reset_mock()
        with mock.patch.object(Client, "open", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            Sandbox("box", _bound=client, _hold=hold).delete()
        hold.close.assert_called_once()

    def test_empty_accepted_and_terminal_fleet_records(self):
        for result in [(404, {}), (410, {}), (200, {"id": "box", "status": "lost"})]:
            self.replies = [(202, b""), result]
            self.box("/v1/sandbox").delete()
            self.assertFalse(self.replies)

    def test_rejects_wrong_identity_and_propagates_failures(self):
        pending = (202, {"status": "deleting"})
        for replies in [
            [(202, {"id": "other", "status": "deleting"})],
            [pending, (200, {"id": "other", "status": "deleted"})],
            [pending, (200, {"id": "box", "status": "failed", "error": "Failed to delete."})],
            [pending, (403, {"message": "Forbidden."})],
        ]:
            self.replies = replies
            with self.assertRaises(SandboxError):
                self.box().delete()
            self.assertFalse(self.replies)

    def test_wait_is_bounded_and_does_not_repeat_delete(self):
        self.replies = [(200, {"status": "deleting"}), (200, {"id": "box", "status": "deleting"})]
        with mock.patch("vmpal._lifecycle.time") as clock, mock.patch("vmpal._client.time", clock):
            clock.monotonic.side_effect = [0, 0, 59, 59, 59.5, 60]
            with self.assertRaisesRegex(SandboxError, "Timed out"):
                self.box().delete()
            clock.sleep.assert_called_once()
        self.assertEqual(self.server.requests, ["DELETE /sandboxes/box", "GET /sandboxes/box"])
        self.assertLessEqual(int(self.calls[-1][1]["timeout_ms"][0]), 1000)

    def test_dropped_connection_does_not_reset_delete_budget(self):
        with mock.patch("vmpal._lifecycle.time") as clock, mock.patch("vmpal._client.time", clock), \
                mock.patch.object(Client, "open", side_effect=TimeoutError) as request:
            clock.monotonic.side_effect = [0, 0, 60]
            with self.assertRaisesRegex(SandboxError, "Timed out"):
                self.box().delete()
            request.assert_called_once()
