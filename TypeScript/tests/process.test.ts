import assert from "node:assert/strict";
import { test } from "node:test";
import { type Client } from "../src/client.ts";
import { Processes, Terminals, SandboxError } from "../src/index.ts";

const base = "/toolbox/box/processes";
const job = { id: "p", kind: "exec", tag: "build", state: "terminal", reason: "exited", exitCode: 0 };
const tty = { id: "t", kind: "pty", state: "running" };
const page = { frames: [{ cursor: "6", channel: "stdout", data: "hello", timestamp: 1234 }],
  nextCursor: "6", firstAvailableCursor: "5", eof: true };

function sandbox(...replies: unknown[]) {
  const calls: { route: string; body: any; query: any }[] = [];
  const client = {
    async call(method: string, path: string, { body, query, again }: any = {}) {
      if (method !== "GET") assert.ok(!again);
      assert.ok(path.startsWith(base));
      calls.push({ route: method + path.slice(base.length), query, body: body && JSON.parse(JSON.stringify(body)) });
      assert.ok(replies.length > 0, "unexpected request");
      const response = replies.shift();
      if (response instanceof Error) throw response;
      return response;
    },
  } as unknown as Client;
  return { calls, process: new Processes(client, "/sandboxes/box", true), pty: new Terminals(client, "/sandboxes/box", true) };
}

test("processes support reconnect, interactive stdin, cursor recovery, signals and cleanup", async () => {
  const { calls, process } = sandbox({ id: "p" }, {}, {}, { items: [job] }, job, new SandboxError("expired", 409),
    { ...page }, { frames: [], eof: false, nextCursor: "6" }, {}, { processIds: ["p"] }, {});
  const p = await process.start(["cat"], { stdin: "open", tag: "build", timeout: 1.5, cwd: "app" });
  await p.writeStdin(new Uint8Array([0, 255]));
  await p.closeStdin();
  assert.deepEqual(await process.list({ tag: "build" }), [job]);
  assert.equal((await process.get(p.id)).exitCode, 0);
  const handle = process.connect(p.id);
  const logs = await handle.logs({ cursor: "3", limit: 1 });
  assert.equal(logs.truncatedHead, true);
  assert.equal(logs.frames[0]!.timestamp, 1234);
  assert.deepEqual((await handle.logs({ cursor: logs.nextCursor })).frames, []);
  await handle.kill({ signal: "TERM", escalateAfter: 1.5, escalateTo: "KILL" });
  assert.deepEqual(await process.killAll({ tag: "build", timeout: 1 }), ["p"]);
  await handle.delete();
  assert.deepEqual(calls.map(c => c.route), ["POST", "POST/p/stdin", "POST/p/stdin", "GET", "GET/p",
    "GET/p/logs", "GET/p/logs", "GET/p/logs", "POST/p/signals", "POST:kill", "DELETE/p"]);
  assert.deepEqual(calls[0]!.body, { kind: "exec", argv: ["cat"], stdin: "open", tag: "build",
    cwd: "/workspace/app", timeoutMs: 1500, keepLogs: "on_exit_ttl" });
  assert.deepEqual(calls[1]!.body, { data: "AP8=", encoding: "base64" });
  assert.deepEqual(calls[2]!.body, { eof: true });
  assert.deepEqual(calls[3]!.query, { tag: "build" });
  assert.deepEqual(calls.slice(5, 8).map(c => c.query.cursor), ["3", "0", "6"]);
  assert.equal(calls[5]!.query.limit, 1);
  assert.deepEqual(calls[8]!.body, { signal: "TERM", escalateAfterMs: 1500, escalateTo: "KILL" });
  assert.deepEqual(calls[9]!.body, { tag: "build", timeoutMs: 1000 });
});

test("shell commands use the existing session and command reader", async () => {
  const shellInfo = { id: "s", kind: "session", state: "running" };
  const { process, calls } = sandbox({ id: "s" }, job, page, job, shellInfo, shellInfo, {});
  const shell = await process.createSession({ cwd: "app", env: { HELLO: "hello" } });
  const result = await process.connectSession(shell.id).run('printf "$HELLO"');
  assert.equal(result.ok, true);
  assert.equal(result.stdout, "hello");
  assert.deepEqual(await shell.get(), shellInfo);
  await shell.delete();
  assert.deepEqual(calls.map(c => c.route), ["POST", "POST", "GET/p/logs", "GET/p", "GET/s", "GET/s", "DELETE/s"]);
  assert.equal(calls[0]!.body.kind, "session");
  assert.deepEqual(calls[1]!.body, { kind: "exec", sessionId: "s", shellCommand: 'printf "$HELLO"',
    stdin: "closed", keepLogs: "on_exit_ttl", timeoutMs: 0 });
});

test("get and delete shell sessions by ID verify the process kind first", async () => {
  const shell = { id: "s", kind: "session", state: "running" };
  const { process, calls } = sandbox(shell, shell, {}, job, tty);
  assert.deepEqual(await process.connectSession("s").get(), shell);
  await process.connectSession("s").delete();
  await assert.rejects(process.connectSession("p").get(), /not a shell session/);
  await assert.rejects(process.connectSession("t").delete(), /not a shell session/);
  assert.deepEqual(calls.map(c => c.route), ["GET/s", "GET/s", "DELETE/s", "GET/p", "GET/t"]);
});

test("terminals reconnect without spawning, resume at a cursor and reject other process kinds", async () => {
  const output = { frames: [{ channel: "pty", data: "AP8=" }], nextCursor: "4", eof: false };
  const { pty, calls } = sandbox({ items: [tty] }, tty, output, tty, {}, job);
  const t = await pty.connect((await pty.list())[0]!.id, { cursor: "3" });
  assert.deepEqual((await t.read()).data, Buffer.from([0, 255]));
  assert.equal(t.cursor, "4");
  await pty.delete(t.id);
  await assert.rejects(pty.delete("p"), /not a terminal/);
  assert.deepEqual(calls.map(c => c.route), ["GET", "GET/t", "GET/t/logs", "GET/t", "DELETE/t", "GET/p"]);
  assert.deepEqual(calls[0]!.query, { kind: "pty" });
  assert.equal(calls[2]!.query.cursor, "3");
});

test("process handles reject invalid operations before sending", async () => {
  const { calls, process, pty } = sandbox();
  await assert.rejects(new Processes({} as Client, "/sandboxes/box", false).list(), /Settings or Fleet/);
  assert.throws(() => process.connect("../p"), SandboxError);
  await assert.rejects(process.killAll({ tag: "" }), SandboxError);
  await assert.rejects(process.start([]), SandboxError);
  await assert.rejects(process.connect("p").logs({ cursor: "-1" }), SandboxError);
  await assert.rejects(pty.connect("t", { cursor: "x" }), SandboxError);
  assert.deepEqual(calls, []);
});
