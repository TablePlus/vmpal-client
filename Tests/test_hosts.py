"""Host execution through Fleet MCP. No network connection or local engine."""

import io
import json
import os
import unittest
from unittest import mock

from vmpal import (FleetAuditActionGroup, FleetAuditActionList, FleetAuditEvent, FleetAuditPage,
                   FleetClient, FleetCommandFailed, FleetComputer, FleetError, FleetResult)
from vmpal import _hosts

TOKEN = "vmpft_test-only"
ID = "AAAAAAAA-0000-4000-8000-000000000001"
HOST = dict(id=ID, name="Build Mac", system="macOS", online=True)
STATUS = dict(kind="computer", executionAvailable=True)
TARGET = dict(computer=ID, vm=ID)
DONE = dict(state="completed", exitCode=0, jobId="one", stdout="hello\n", stderr="", user="builder", elevated=False)


def response(result=None, *, status=200, raw=None, **fields):
    if raw is None:
        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result, **fields}).encode()
    return mock.Mock(status=status, read=io.BytesIO(raw).read)


def answer(**data):
    return response({"structuredContent": data})


class HostTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch("vmpal._hosts.http.client.HTTPSConnection")
        self.https = patch.start()
        self.addCleanup(patch.stop)
        self.connection = self.https.return_value
        self.fleet = FleetClient(TOKEN)

    def replies(self, *items):
        self.connection.getresponse.side_effect = items

    def calls(self):
        calls = []
        for request in self.connection.request.call_args_list:
            method, path, body, headers = request.args
            self.assertEqual((method, path), ("POST", "/v1/fleet/mcp"))
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(headers["Accept"], "application/json, text/event-stream")
            self.assertEqual(headers["MCP-Protocol-Version"], "2025-06-18")
            data = json.loads(body)
            params = data.pop("params")
            self.assertEqual(data, {"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
            calls.append((params["name"], params["arguments"]))
        return calls

    @mock.patch.dict(os.environ, VMPAL_API_KEY="sandbox", VMPAL_V1_API_URL="http://example.invalid",
                     VMPAL_FLEET_TOKEN="another-token", HTTPS_PROXY="http://example.invalid")
    def test_explicit_token_and_pinned_host(self):
        for token in (None, "", "a b", "key\n", "a\r\nheader", "vmpal_sk_x", "vmpal_sb_x", "vmpfr_x"):
            with self.assertRaises(FleetError):
                FleetClient(token)
        self.https.assert_not_called()
        self.replies(answer(computers=[HOST]), answer(**STATUS),
                     response({"content": [{"type": "text", "text": json.dumps(DONE)}]}))
        host = self.fleet.computer("build MAC")
        self.assertIsInstance(host, FleetComputer)
        self.assertEqual((host.id, host.name, host.system, host.online), (ID, "Build Mac", "macOS", True))
        self.assertNotIn(TOKEN, repr(host))
        self.assertNotIn(TOKEN, repr(self.fleet))
        result = host.exec(["printf", "", "a; $USER"], cwd="/tmp", env={"A": "b"}, timeout_seconds=86400, check=True)
        self.assertIsInstance(result, FleetResult)
        self.assertTrue(result.ok)
        self.assertEqual((result.stdout, result.user, result.elevated), ("hello\n", "builder", False))
        self.assertEqual(self.calls(), [
            ("fleet_list_computers", {}),
            ("vmpal_status", TARGET),
            ("vmpal_exec", dict(TARGET, command="printf", args=["", "a; $USER"], cwd="/tmp", env={"A": "b"},
                                timeoutSeconds=86400, waitSeconds=20)),
        ])
        for call in self.https.call_args_list:
            self.assertEqual(call.args, ("vmpal.com",))
            self.assertGreater(call.kwargs["timeout"], 0)
        self.assertEqual(self.connection.close.call_count, 3)

    def test_audit_actions(self):
        actions = ["host.online", "host.recoveryKey.view"]
        self.replies(answer(targets=[dict(targetType="host", actions=actions, detail="never-expose")]))
        catalog = self.fleet.list_audit_actions()
        self.assertEqual(catalog, FleetAuditActionList([FleetAuditActionGroup("host", actions)]))
        self.assertEqual(self.calls(), [("fleet_list_audit_actions", {})])
        self.assertNotIn("never-expose", repr(catalog))
        for bad in (answer(events=[dict(detail="never-expose")]),
                    answer(targets=[dict(targetType="host", actions=["agent.tool"])]),
                    answer(targets=[dict(targetType="host", actions=["host.online", "host.online"])]),
                    answer(targets=[dict(targetType="host", actions=["host.bad value"])]),
                    answer(targets=[dict(targetType="host", actions=None)])):
            self.replies(bad)
            with self.assertRaises(FleetError) as err:
                self.fleet.list_audit_actions()
            self.assertNotIn("never-expose", str(err.exception))

    def test_audit_summary(self):
        cursor = str(2**53 + 1)
        events = [dict(id=str(int(cursor) + i), at="2026-11-12T10:04:30Z", action="agent.tool",
                       actor="test", actorKind="user", hostId=ID, host="Build Mac", tool="vmpal_exec",
                       outcome="answered", detail="never-expose") for i in reversed(range(50))]
        self.replies(answer(summary=True, events=events, nextBefore=cursor),
                     answer(summary=True, events=[], nextBefore=""),
                     answer(summary=True, events=[], nextBefore=""))
        first = self.fleet.list_audit_logs(action="agent.tool")
        self.assertIsInstance(first, FleetAuditPage)
        self.assertIsInstance(first.events[0], FleetAuditEvent)
        self.assertEqual((first.events[0].host_id, first.events[0].tool), (ID, "vmpal_exec"))
        self.assertNotIn("never-expose", repr(first))
        last = self.fleet.list_audit_logs(action="agent.tool", before=first.next_before)
        self.assertEqual(last, FleetAuditPage([], ""))
        self.fleet.list_audit_logs()
        self.assertEqual(self.calls(), [
            ("fleet_activity", dict(summary=True, action="agent.tool")),
            ("fleet_activity", dict(summary=True, action="agent.tool", cursor=cursor)),
            ("fleet_activity", dict(summary=True)),
        ])

    def test_audit_rejects_invalid_filters_and_full_activity(self):
        for args in [dict(action="host.online&host=all"), dict(before="01"), dict(before=-1),
                     dict(before=str(2**63))]:
            with self.assertRaises(FleetError):
                self.fleet.list_audit_logs(**args)
        self.https.assert_not_called()
        event = dict(id="3", at="2026-11-12T10:04:30Z", action="host.online", actor="test",
                     actorKind="user", hostId=ID, host="Build Mac", tool="", outcome="")
        for bad in [answer(events=[dict(detail="never-expose")], more=False),
                    answer(summary=True, events=[event], nextBefore=""),
                    answer(summary=True, events=[], nextBefore="never-expose"),
                    answer(summary=True, events=[])]:
            self.replies(bad)
            with self.assertRaises(FleetError) as caught:
                self.fleet.list_audit_logs(action="agent.tool")
            self.assertNotIn("never-expose", str(caught.exception))

    def test_id_first_exact_unique_name_and_offline(self):
        offline = dict(HOST, id=ID[:-1] + "2", name="BUILD MAC", online=False)
        self.replies(answer(computers=[dict(offline, name=ID), HOST]),
                     answer(computers=[offline, HOST]), answer(computers=[HOST]), answer(computers=[offline]))
        self.assertEqual(self.fleet.computer(ID.lower()).id, ID)
        with self.assertRaisesRegex(FleetError, "Ambiguous"):
            self.fleet.computer("Build Mac")
        with self.assertRaisesRegex(FleetError, "No matching"):
            self.fleet.computer("Build")
        host = self.fleet.list_computers()[0]
        with self.assertRaisesRegex(FleetError, "offline"):
            host.exec(["whoami"])
        self.assertEqual(self.calls(), [("fleet_list_computers", {})] * 4)

    def test_removed_id_never_matches_a_display_name(self):
        self.replies(answer(computers=[dict(HOST, id=ID[:-1] + "2", name=ID)]))
        with self.assertRaisesRegex(FleetError, "No matching"):
            self.fleet.computer(ID.lower())
        self.assertEqual(self.calls(), [("fleet_list_computers", {})])

    def test_explicit_fleet_uuid_alone_or_with_duplicate_name(self):
        other = dict(HOST, id=ID[:-1] + "2", online=False)
        self.replies(*(answer(computers=[other, HOST]) for _ in range(4)))
        self.assertEqual(self.fleet.computer(fleet_uuid=ID.lower()).id, ID)
        self.assertEqual(self.fleet.computer("BUILD MAC", fleet_uuid=ID).id, ID)
        self.assertEqual(self.fleet.computer(ID, fleet_uuid=ID.lower()).id, ID)
        self.assertFalse(self.fleet.computer("Build Mac", fleet_uuid=other["id"]).online)

    def test_explicit_fleet_uuid_never_falls_back_to_a_name(self):
        other = dict(HOST, id=ID[:-1] + "2", name="Other Mac")
        self.replies(*(answer(computers=[HOST, other]) for _ in range(3)))
        for selector, target in (("Other Mac", ID), (other["id"], ID), ("Build Mac", ID[:-1] + "3")):
            with self.assertRaisesRegex(FleetError, "No matching"):
                self.fleet.computer(selector, fleet_uuid=target)
        self.assertEqual(self.calls(), [("fleet_list_computers", {})] * 3)

    def test_invalid_explicit_fleet_uuid_rejected_locally(self):
        for invalid in (None, "", 42, "Build Mac", ID + " ", ID.replace("-", ""), "{" + ID + "}"):
            with self.assertRaisesRegex(FleetError, "UUID"):
                self.fleet.computer("Build Mac", fleet_uuid=invalid)
        with self.assertRaises(FleetError):
            self.fleet.computer()
        self.https.assert_not_called()

    def test_metadata_disambiguates_online_and_offline_names(self):
        other = dict(HOST, id=ID[:-1] + "2", model="Mac mini", group="Home", online=False)
        self.replies(answer(computers=[HOST, other]), answer(computers=[HOST, other]))
        with self.assertRaisesRegex(FleetError, "Ambiguous"):
            self.fleet.computer(HOST["name"])
        computers = self.fleet.list_computers()
        self.assertEqual([(c.id, c.model, c.group, c.online) for c in computers],
                         [(ID, "", "", True), (other["id"], "Mac mini", "Home", False)])

    def test_invalid_host_or_status_never_starts_command(self):
        for invalid in (None, "", "Build Mac"):
            self.replies(answer(computers=[dict(HOST, id=invalid)]))
            with self.assertRaises(FleetError):
                self.fleet.computer("Build Mac")
        self.replies(answer(computers=[HOST]), answer(kind="vm", executionAvailable=True),
                     answer(kind="computer", executionAvailable=False), answer(kind="computer", executionAvailable=1))
        host = self.fleet.computer(ID)
        for _ in range(3):
            with self.assertRaises(FleetError):
                host.exec(["whoami"])
        self.assertNotIn("vmpal_exec", [name for name, _ in self.calls()])

    def test_invalid_command_rejected_locally(self):
        self.replies(answer(computers=[HOST]))
        host = self.fleet.computer(ID)
        for args in ("ls", [], [" "], ["ls", 3], ["ls", "\0"]):
            with self.assertRaises(FleetError):
                host.exec(args)
        for options in (dict(cwd=""), dict(env={"A": 2}), dict(env={"=": "ok"}),
                        *(dict(timeout_seconds=n) for n in (0, -1, 86401, True, 1.5))):
            with self.assertRaises(FleetError):
                host.exec(["ls"], **options)
        self.assertEqual(self.calls(), [("fleet_list_computers", {})])

    @mock.patch("vmpal._hosts.time.sleep")
    def test_wait_without_replaying_or_offsets(self, sleep):
        self.replies(answer(computers=[HOST]), answer(**STATUS), answer(jobId="one", state="running", pollAfterMs=500),
                     answer(jobId="one", state="cancelling"), answer(**dict(DONE, exitCode=None, cancelled=True,
                                                                          truncated=True, stderr="stopped")))
        result = self.fleet.computer(ID).exec(["build"])
        self.assertFalse(result.ok)
        self.assertTrue(result.cancelled and result.truncated)
        self.assertEqual((result.job_id, result.exit_code, result.stderr), ("one", None, "stopped"))
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(self.calls()[2:], [
            ("vmpal_exec", dict(TARGET, command="build", args=[], waitSeconds=20)),
            ("vmpal_exec_result", dict(TARGET, jobId="one", waitSeconds=20)),
            ("vmpal_exec_result", dict(TARGET, jobId="one", waitSeconds=20)),
        ])

    def test_check_preserves_failed_result(self):
        self.replies(answer(computers=[HOST]))
        host = self.fleet.computer(ID)
        for ending in (dict(exitCode=2), dict(state="failed", error="interrupted"), dict(timedOut=True)):
            self.replies(answer(**STATUS), answer(**dict(DONE, **ending)))
            with self.assertRaises(FleetCommandFailed) as caught:
                host.exec(["build"], check=True)
            self.assertFalse(caught.exception.result.ok)
            self.assertEqual(caught.exception.result.stdout, "hello\n")

    @mock.patch("vmpal._hosts.time.sleep")
    def test_windows_terminal_reply(self, sleep):
        terminal = answer(state="completed", exitCode=0, error=None, elevated=None, user=None)
        self.replies(answer(computers=[dict(HOST, system="Windows")]), answer(**STATUS), terminal,
                     answer(**STATUS), answer(jobId="one", state="running"),
                     answer(state="completed", exitCode=0, error=None, elevated=None, user=None))
        host = self.fleet.computer(ID)
        self.assertEqual(host.exec(["whoami"], check=True).job_id, "")
        self.assertEqual(host.exec(["whoami"], check=True).job_id, "one")

    @mock.patch("vmpal._hosts.time.monotonic", side_effect=[0, 61])
    def test_client_wait_expires_without_replaying_or_cancelling(self, clock):
        self.replies(answer(computers=[HOST]), answer(**STATUS), answer(jobId="one", state="running"))
        with self.assertRaisesRegex(FleetError, "may still be running"):
            self.fleet.computer(ID).exec(["build"], timeout_seconds=1)
        self.assertEqual([name for name, _ in self.calls()], ["fleet_list_computers", "vmpal_status", "vmpal_exec"])

    @mock.patch("vmpal._hosts.time.sleep")
    def test_malformed_result_or_lost_reply_never_restarts_or_cancels(self, sleep):
        self.replies(answer(computers=[HOST]))
        host = self.fleet.computer(ID)
        for tail in ((answer(state="running"),), (answer(state="unknown", jobId="one"),),
                     (answer(**dict(DONE, exitCode=False)),), (TimeoutError(),),
                     (answer(state="running", jobId="other"), answer(**DONE)),
                     (answer(state="running", jobId="one"), ConnectionResetError())):
            self.connection.reset_mock()
            self.replies(answer(**STATUS), *tail)
            with self.assertRaises(FleetError):
                host.exec(["build"])
            self.assertEqual([name for name, _ in self.calls()],
                             ["vmpal_status", "vmpal_exec"] + ["vmpal_exec_result"] * (len(tail) - 1))

    def test_protocol_and_transport_fail_closed(self):
        for bad in (response(status=307), response(status=401), response(status=503),
                    response(error={"message": "invalid " + TOKEN}),
                    response({"isError": True, "content": [{"type": "text", "text": TOKEN}]}),
                    response({"structuredContent": {"computers": []}}, id=2), response(raw=b"bad json"),
                    response({"content": [{"type": "text", "text": "[]"}]}), answer(computers=[{}])):
            self.connection.reset_mock()
            self.replies(bad)
            with self.assertRaises(FleetError) as caught:
                self.fleet.list_computers()
            self.assertNotIn(TOKEN, str(caught.exception))
            self.connection.request.assert_called_once()
            self.connection.close.assert_called_once()
        with mock.patch.object(_hosts, "_MAX_RESPONSE", 20), self.assertRaisesRegex(FleetError, "size"):
            self.replies(answer(computers=[]))
            self.fleet.list_computers()


if __name__ == "__main__":
    unittest.main()
