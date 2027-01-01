import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import https from "node:https";
import { Readable } from "node:stream";
import { test, type TestContext } from "node:test";
import { inspect } from "node:util";
import { FleetClient, FleetCommandFailed, FleetComputer, FleetError, type FleetComputerOptions } from "../src/index.ts";

const token = "vmpft_test-only";
const id = "aaaaaaaa-1111-4000-8000-000000000001";
const mac = { id, name: "Build Mac", system: "macos", online: true };
const target = { computer: id, vm: id };
const list = { computers: [mac] };
const ready = { kind: "computer", executionAvailable: true };
const done = { state: "completed", exitCode: 0, stdout: "hello\n", stderr: "", user: "ci", elevated: false, jobId: "one" };
const running = { state: "running", jobId: "one", pollAfterMs: 10 };
const rpc = (result: unknown) => JSON.stringify({ jsonrpc: "2.0", id: 1, result });

// Replace only the socket boundary. Exercise the actual request, parser and polling code.
function mockFleet(t: TestContext, ...answers: unknown[]) {
  const calls: { name: string; arguments: Record<string, unknown> }[] = [];
  const requests: https.RequestOptions[] = [];
  t.mock.method(https, "request", (options: https.RequestOptions, receive: (response: Readable) => void) => {
    requests.push(options);
    const req = new EventEmitter();
    return Object.assign(req, {
      end(body: string) {
        const { params, ...envelope } = JSON.parse(body);
        assert.deepEqual(envelope, { jsonrpc: "2.0", id: 1, method: "tools/call" });
        calls.push(params);
        const next = answers.shift();
        const answer = typeof next === "function" ? next() : next;
        if (answer instanceof Error) return req.emit("error", answer);
        const statusCode = typeof answer === "number" ? answer : 200;
        const text = typeof answer === "string" ? answer : rpc({ structuredContent: answer });
        receive(Object.assign(Readable.from([Buffer.from(text)]), { statusCode }));
      },
    });
  });
  return { client: new FleetClient(token), calls, requests };
}

test("only an explicit personal token goes to the fixed Fleet endpoint", async t => {
  const { client, requests, calls } = mockFleet(t, list, ready, rpc({ content: [{ type: "text", text: JSON.stringify(done) }] }));
  const saved = process.env;
  process.env = { ...saved, VMPAL_API_KEY: "sandbox", VMPAL_V1_API_URL: "http://example.invalid", HTTPS_PROXY: "http://example.invalid" };
  t.after(() => { process.env = saved; });
  for (const value of [undefined, "", "a b", "a\n", "a\r\nb", "vmpal_sk_test", "vmpal_sb_test", "vmpfr_test"]) {
    assert.throws(() => new FleetClient(value as string), FleetError);
  }
  const host = await client.computer(" bUild Mac ");
  assert(host instanceof FleetComputer);
  assert.deepEqual({ ...host }, { ...mac, model: "", group: "" });
  assert(!inspect([client, host]).includes(token) && !JSON.stringify([client, host]).includes(token));
  const opts = { cwd: "/tmp", env: { A: "1" }, timeoutSeconds: 86400 };
  const result = await host.exec(["echo", "", "a; $HOME"], { ...opts, check: true });
  assert.deepEqual(result, { ...done, ok: true, timedOut: false, cancelled: false, error: "", truncated: false });
  assert.deepEqual(calls, [
    { name: "fleet_list_computers", arguments: {} },
    { name: "vmpal_status", arguments: target },
    { name: "vmpal_exec", arguments: { ...target, ...opts, command: "echo", args: ["", "a; $HOME"], waitSeconds: 20 } },
  ]);
  for (const r of requests) {
    assert.deepEqual([r.hostname, r.path, r.method, r.agent], ["vmpal.com", "/v1/fleet/mcp", "POST", false]);
    assert.deepEqual(r.headers, {
      Authorization: "Bearer " + token, Accept: "application/json, text/event-stream",
      "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18",
    });
    assert(r.signal instanceof AbortSignal);
  }
});

test("select by ID even when names collide across online and offline computers", async t => {
  const workstation = { ...mac, model: "Mac mini", group: "Office" };
  const duplicate = { ...mac, id: "bbbbbbbb-1111-4000-8000-000000000002", name: "BUILD MAC", online: false };
  const both = { computers: [workstation, duplicate] };
  const { client, calls } = mockFleet(t, both, both, { computers: [{ ...duplicate, name: id, online: true }] });
  await assert.rejects(client.computer("Build Mac"), /Ambiguous/);
  const selected = await client.computer(" " + id.toUpperCase() + " ");
  assert.deepEqual({ ...selected }, workstation);
  await assert.rejects(client.computer(id), /No matching/);
  assert(calls.every(c => c.name === "fleet_list_computers"));
});

test("fleetUUID pins duplicate names and checks both selectors before executing", async t => {
  const other = { ...mac, id: "bbbbbbbb-1111-4000-8000-000000000002", online: false };
  const both = { computers: [other, mac] };
  const { client, calls } = mockFleet(t, both, ready, done, both, list, list, list, list);
  const pin = { fleetUUID: id.toUpperCase() };
  const host = await client.computer(" build MAC ", pin);
  assert.equal(host.id, id);
  await host.exec(["whoami"]);
  assert.equal(calls[2]!.arguments.computer, id);
  assert.equal(calls[2]!.arguments.vm, id);
  assert.equal((await client.computer({ fleetUUID: other.id })).id, other.id);
  assert.equal((await client.computer(id, pin)).id, id);
  await assert.rejects(client.computer("Build", pin), /does not match/);
  await assert.rejects(client.computer(other.id, pin), /does not match/);
  await assert.rejects(client.computer(mac.name, { fleetUUID: other.id }), /No matching/);
});

test("invalid fleetUUID never falls back to a name or contacts Fleet", async t => {
  const { client, calls } = mockFleet(t);
  const bad: unknown[] = [null, undefined, {}, { fleetUUID: null }, { fleetUUID: undefined }, { fleetUUID: "" },
    { fleetUUID: "   " }, { fleetUUID: "not-a-uuid" }, { fleetUUID: 123 }, { fleetUUID: id + "-bad" }];
  for (const options of bad) {
    await assert.rejects(client.computer(mac.name, options as FleetComputerOptions), FleetError);
    await assert.rejects(client.computer(options as FleetComputerOptions), FleetError);
  }
  assert.equal(calls.length, 0);
});

test("exact ID wins over names, names must be unique and offline, disabled or non-host targets cannot execute", async t => {
  const other = { ...mac, id: "bbbbbbbb-1111-4000-8000-000000000002" };
  const { client, calls } = mockFleet(t, { computers: [{ ...other, name: id }, mac] }, list,
    { computers: [mac, { ...other, name: mac.name.toUpperCase() }] }, { computers: [{ ...mac, online: false }] },
    { computers: [{ ...mac, id: "" }] }, { ...ready, kind: "vm" }, { ...ready, executionAvailable: false }, { kind: "computer" });
  const host = await client.computer(id.toUpperCase());
  assert.equal(host.id, id);
  await assert.rejects(client.computer("build"), /No matching/);
  await assert.rejects(client.computer(mac.name), /Ambiguous/);
  const offline = await client.computer(mac.name);
  assert.equal(offline.online, false);
  await assert.rejects(offline.exec(["whoami"]), /offline/);
  await assert.rejects(client.listComputers(), FleetError);
  for (let i = 0; i < 3; i++) await assert.rejects(host.exec(["whoami"]), FleetError);
  assert.equal(calls.filter(c => c.name === "vmpal_exec").length, 0);
});

test("invalid command options fail before status or execution", async t => {
  const { client, calls } = mockFleet(t, list);
  const [host] = await client.listComputers();
  for (const argv of ["ls", [], ["  "], ["ls", 4], ["ls", "a\0b"], Array(2)]) {
    await assert.rejects(host!.exec(argv as string[]), FleetError);
  }
  for (const timeoutSeconds of [0, -1, 1.2, NaN, 86401]) await assert.rejects(host!.exec(["ls"], { timeoutSeconds }), FleetError);
  const invalidEnv: unknown[] = [{ "a=b": "x" }, { A: "\0" }, { B: 5 }, []];
  for (const env of invalidEnv) {
    await assert.rejects(host!.exec(["ls"], { env: env as Record<string, string> }), FleetError);
  }
  await assert.rejects(host!.exec(["ls"], { cwd: "" }), FleetError);
  await assert.rejects(host!.exec(["ls"], { signal: AbortSignal.abort() }), FleetError);
  assert.equal(calls.length, 1);
});

test("poll only the original job, without offsets, and accept Windows results without jobId", async t => {
  const result = { state: "completed", exitCode: 2, stdout: "last", stderr: "oops", error: null, elevated: null, user: null, truncated: true };
  const { client, calls } = mockFleet(t, list, ready, running, { ...running, state: "cancelling" }, result, ready, result);
  const host = await client.computer(id);
  const answer = await host.exec(["build"]);
  assert.equal(answer.jobId, "one");
  assert.equal(answer.exitCode, 2);
  assert.equal(answer.stdout, "last");
  assert(answer.truncated && !answer.ok);
  const poll = { name: "vmpal_exec_result", arguments: { ...target, waitSeconds: 20, jobId: "one" } };
  assert.deepEqual(calls.slice(2), [
    { name: "vmpal_exec", arguments: { ...target, command: "build", args: [], waitSeconds: 20 } }, poll, poll,
  ]);
  assert.equal((await host.exec(["build"])).jobId, "");
});

test("check preserves failed results without exposing command arguments or output in errors", async t => {
  const endings = [{ exitCode: 4 }, { timedOut: true }, { cancelled: true }, { error: "stopped" }, { state: "failed", exitCode: null }];
  const { client } = mockFleet(t, list, ...endings.flatMap(end => [ready, { ...done, stdout: "sensitive", ...end }]));
  const host = await client.computer(id);
  for (const end of endings) {
    await assert.rejects(host.exec(["echo", "sensitive"], { check: true }), error => {
      assert(error instanceof FleetCommandFailed && error instanceof FleetError);
      assert(!error.result.ok && !inspect(error).includes("sensitive"));
      assert.equal(error.result.stdout, "sensitive");
      assert.equal(error.result.error, end.error ?? "");
      return true;
    });
  }
});

test("malformed, lost and aborted answers never restart or cancel a command", async t => {
  const abort = new AbortController();
  const bad = [new Error(token), { state: "running" }, { ...done, state: "unknown" }, { ...done, exitCode: false }];
  const { client, calls } = mockFleet(t, list, ...bad.flatMap(value => [ready, value]),
    ready, running, { ...done, jobId: "other" }, ready, running, new Error(token), ready, () => { abort.abort(); return running; });
  const host = await client.computer(id);
  for (let i = 0; i < bad.length + 2; i++) await assert.rejects(host.exec(["build"]), FleetError);
  await assert.rejects(host.exec(["build"], { signal: abort.signal }), FleetError);
  assert.equal(calls.filter(c => c.name === "vmpal_exec").length, bad.length + 3);
  assert.equal(calls.filter(c => c.name === "vmpal_exec_result").length, 2);
  assert(!calls.some(c => "cancel" in c.arguments));
});

test("HTTP, transport, JSON-RPC, tool and oversized errors keep the token private", async t => {
  const answers = [307, 401, 503, new Error(token), "invalid " + token, "x".repeat((8 << 20) + 1),
    JSON.stringify({ jsonrpc: "2.0", id: 1, error: { message: "denied " + token } }),
    rpc({ isError: true, content: [{ type: "text", text: token }] }),
    rpc({ content: [{ type: "text", text: "[]" }] }), rpc({ structuredContent: [] }),
    JSON.stringify({ jsonrpc: "2.0", id: 2, result: { structuredContent: list } })];
  const { client, calls } = mockFleet(t, ...answers);
  for (const item of answers) {
    await assert.rejects(client.listComputers(), error => {
      assert(error instanceof FleetError && !inspect(error).includes(token));
      if (typeof item === "number") assert.equal(error.status, item);
      return true;
    });
  }
  assert.equal(calls.length, answers.length);
});

test("Fleet audit lists supported filters without requesting any activity", async t => {
  const target = { targetType: "host", actions: ["host.online", "host.recoveryKey.view"] };
  const bad = [
    { events: [{ detail: "never-expose" }] },
    { targets: [{ targetType: "host", actions: ["agent.tool"] }] },
    { targets: [{ targetType: "host", actions: ["host.online", "host.online"] }] },
    { targets: [{ targetType: "host", actions: ["host.bad value"] }] },
    { targets: [{ targetType: "host", actions: null }] },
  ];
  const { client, calls } = mockFleet(t, { targets: [{ ...target, detail: "never-expose" }] }, ...bad);
  await assert.rejects(client.listAuditActions({ signal: AbortSignal.abort() }), FleetError);
  assert.deepEqual(await client.listAuditActions(), { targets: [target] });
  assert.deepEqual(calls, [{ name: "fleet_list_audit_actions", arguments: {} }]);
  for (let i = 0; i < bad.length; i++) {
    await assert.rejects(client.listAuditActions(), error => error instanceof FleetError && !error.message.includes("never-expose"));
  }
});

test("Fleet audit uses summary mode, retains precise cursors and returns only metadata", async t => {
  const cursor = "9007199254740993";
  const events = Array.from({ length: 50 }, (_, i) => ({
    id: String(BigInt(cursor) + BigInt(49 - i)), at: "2026-11-12T10:04:30Z", actorKind: "user", actor: "test",
    action: "agent.tool", hostId: id, host: "Build Mac", tool: "vmpal_exec", outcome: "answered", detail: "never-expose",
  }));
  const empty = { summary: true, events: [], nextBefore: "" };
  const { client, calls } = mockFleet(t, { summary: true, events, nextBefore: cursor }, empty, empty);
  const first = await client.listAuditLogs({ action: "agent.tool" });
  assert.equal(first.events[0]!.hostId, id);
  assert.equal(first.events[0]!.tool, "vmpal_exec");
  assert(!JSON.stringify(first).includes("never-expose"));
  assert.deepEqual(await client.listAuditLogs({ action: "agent.tool", before: first.nextBefore }),
    { events: [], nextBefore: "" });
  await client.listAuditLogs();
  assert.deepEqual(calls, [
    { name: "fleet_activity", arguments: { summary: true, action: "agent.tool" } },
    { name: "fleet_activity", arguments: { summary: true, action: "agent.tool", cursor } },
    { name: "fleet_activity", arguments: { summary: true } },
  ]);
});

test("Fleet audit rejects bad filters, full activity, mismatched events and invalid pagination", async t => {
  const event = { id: "3", at: "2026-11-12T10:04:30Z", actorKind: "user", actor: "test", action: "host.online",
    hostId: id, host: "Build Mac", tool: "", outcome: "" };
  const bad = [
    { events: [{ detail: "never-expose" }], more: false },
    { summary: true, events: [event], nextBefore: "" },
    { summary: true, events: [], nextBefore: "never-expose" },
    { summary: true, events: [] },
  ];
  const { client, calls } = mockFleet(t, ...bad);
  for (const options of [{ action: "bad&scope=all" }, { before: "01" }, { before: "-1" }, { before: "9223372036854775808" }]) {
    await assert.rejects(client.listAuditLogs(options), FleetError);
  }
  await assert.rejects(client.listAuditLogs({ signal: AbortSignal.abort() }), FleetError);
  assert.equal(calls.length, 0);
  for (let i = 0; i < bad.length; i++) {
    await assert.rejects(client.listAuditLogs({ action: "agent.tool" }),
      error => error instanceof FleetError && !error.message.includes("never-expose"));
  }
});
