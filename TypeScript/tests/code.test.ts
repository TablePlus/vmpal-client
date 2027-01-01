import assert from "node:assert/strict";
import { test } from "node:test";
import { SandboxError, type Client } from "../src/client.ts";
import { createCodeSession, deleteCodeSession, listCodeSessions, runCode } from "../src/code.ts";

const box = "/sandboxes/linux";
const session = { id: "ctx_x", kernel: "typescript", cwd: "/workspace/src", active: true, kernelProcessId: "k1", processIds: [] };

test("code sessions preserve their language and working directory and return typed MIME bundles", async () => {
  let deleted = false;
  const client = {
    async call(method: string, path: string, { body, query, again }: any = {}) {
      switch (method + " " + path) {
        case "POST /toolbox/linux/sessions":
          assert.deepEqual(body, { kernel: "typescript", cwd: "/workspace/src", env: { X: "1" } });
          assert.ok(!again);
          return session;
        case "GET /toolbox/linux/sessions":
          return { items: [session] };
        case "DELETE /toolbox/linux/sessions/ctx_x":
          deleted = true;
          return;
        case "POST /toolbox/linux/processes":
          assert.deepEqual(JSON.parse(JSON.stringify(body)), { kind: "code", sessionId: "ctx_x", code: "1+1", timeoutMs: 1250 });
          assert.ok(!again);
          return { id: "p", sessionId: "ctx_x" };
        case "GET /toolbox/linux/processes/p/logs":
          assert.equal(query.encoding, "text");
          if (query.cursor === "0") return { frames: [
            { channel: "stdout", data: "a" }, { channel: "display", data: JSON.stringify({ data: { "image/png": "YWJj" } }) }
          ], nextCursor: "2", eof: false };
          assert.equal(query.cursor, "2");
          return { frames: [
            { channel: "stderr", data: "warning" }, { channel: "stdout", data: "b" },
            { channel: "execute_result", data: JSON.stringify({ data: { "text/plain": "2", "application/json": { value: 2 } } }) }
          ], nextCursor: "5", eof: true };
        case "GET /toolbox/linux/processes/p":
          return { state: "terminal", reason: "exited", exitCode: 0 };
        default:
          assert.fail(method + " " + path);
      }
    },
  } as unknown as Client;
  const created = await createCodeSession(client, box, true, { language: "typescript", cwd: "src", env: { X: "1" } });
  assert.deepEqual(await listCodeSessions(client, box, true), [created]);
  const result = await runCode(client, box, true, "1+1", { sessionId: created.id, timeout: 1.25 });
  assert.deepEqual(result, { ok: true, reason: "exited", signal: null, exitCode: 0, sessionId: "ctx_x",
    stdout: "ab", stderr: "warning", truncated: false, errors: [], outputs: [
      { channel: "display", data: { "image/png": "YWJj" } },
      { channel: "execute_result", data: { "text/plain": "2", "application/json": { value: 2 } } },
    ] });
  await deleteCodeSession(client, box, true, created.id);
  assert.ok(deleted);
});

test("a kernel exception is returned with the traceback, separate from API failures", async () => {
  const failure = { ename: "NameError", evalue: "undefined", traceback: ["line 1"] };
  const client = {
    async call(method: string, path: string, { body }: any = {}) {
      if (method === "POST") {
        assert.equal(body.language, "python");
        return { id: "p", sessionId: "code-python" };
      }
      if (path.endsWith("/logs")) return { frames: [{ channel: "error", data: JSON.stringify(failure) }],
        eof: true, nextCursor: "8", truncatedHead: true };
      return { state: "terminal", reason: "exited", exitCode: 1 };
    },
  } as unknown as Client;
  const result = await runCode(client, box, true, "oops");
  assert.equal(result.ok, false);
  assert.equal(result.truncated, true);
  assert.deepEqual(result.errors, [failure]);
});

test("malformed output interrupts the run without retrying it or exposing source in errors", async () => {
  let started = 0, stopped = 0;
  const client = {
    async call(_method: string, path: string, { body }: any = {}) {
      if (path.endsWith("/processes")) { ++started; return { id: "p", sessionId: "code-python" }; }
      if (path.endsWith("/logs")) return { frames: [{ channel: "display", data: "private data" }], nextCursor: "1", eof: true };
      assert.equal(path, "/toolbox/linux/processes/p/signals");
      assert.equal(body.signal, "SIGINT");
      ++stopped;
    },
  } as unknown as Client;
  await assert.rejects(runCode(client, box, true, "private source"), { message: "Invalid interpreter event." });
  assert.equal(started, 1);
  assert.equal(stopped, 1);
});

test("code and session operations require a keyed Linux sandbox and validate paths", async () => {
  const client = {} as Client;
  for (const path of ["/sandboxes/native", "/sandboxes/vm_clone"]) {
    await assert.rejects(runCode(client, path, false, "1"), /Settings or Fleet/);
    await assert.rejects(createCodeSession(client, path, false), /Settings or Fleet/);
  }
  await assert.rejects(deleteCodeSession(client, box, true, ".."), SandboxError);
  await assert.rejects(runCode(client, box, true, "1", { timeout: NaN }), SandboxError);
});

test("isolated runs get separate interpreters and release them after normal and guest failures", async () => {
  const created: string[] = [], removed: string[] = [];
  const client = {
    async call(method: string, route: string, { body }: any = {}) {
      if (route.endsWith("/sessions")) {
        assert.deepEqual(body, { kernel: "typescript", cwd: "/workspace/src", env: { X: "1" } });
        const id = "ctx_" + created.length;
        created.push(id);
        return { ...session, id };
      }
      if (route.endsWith("/processes")) {
        assert.deepEqual(body, { kind: "code", code: "run", sessionId: body.sessionId, timeoutMs: 1000 });
        assert.ok(created.includes(body.sessionId));
        return { id: body.sessionId, sessionId: body.sessionId };
      }
      if (route.endsWith("/logs")) return { frames: [], eof: true, nextCursor: "0" };
      if (method === "DELETE") {
        removed.push(route.split("/").at(-1)!);
        return;
      }
      return { state: "terminal", reason: "exited", exitCode: route.endsWith("ctx_0") ? 0 : 1 };
    },
  } as unknown as Client;
  const results = await Promise.all([0, 1].map(() => runCode(client, box, true, "run",
    { isolated: true, language: "typescript", cwd: "src", env: { X: "1" }, timeout: 1 })));
  assert.deepEqual(created, ["ctx_0", "ctx_1"]);
  assert.deepEqual(results.map(r => r.sessionId), created);
  assert.deepEqual(results.map(r => r.ok), [true, false]);
  assert.deepEqual(removed.sort(), created);
});

test("isolated sessions clean up after failed process creation and report both failures", async () => {
  let starts = 0, deletes = 0;
  const failure = new SandboxError("Failed to start");
  const cleanup = new SandboxError("Failed to clean up");
  const client = {
    async call(method: string, route: string) {
      if (route.endsWith("/sessions")) { starts++; return session; }
      if (route.endsWith("/processes")) throw failure;
      assert.equal(method + " " + route, "DELETE /toolbox/linux/sessions/ctx_x");
      if (++deletes === 2) throw cleanup;
    },
  } as unknown as Client;
  await assert.rejects(runCode(client, box, true, "run", { isolated: true, sessionId: "ctx_x" }), /sessionId/);
  await assert.rejects(runCode(client, box, true, "run", { isolated: true, timeout: -1 }), /timeout/);
  assert.equal(starts, 0);
  await assert.rejects(runCode(client, box, true, "run", { isolated: true }), err => err === failure);
  await assert.rejects(runCode(client, box, true, "run", { isolated: true }), err => {
    assert(err instanceof AggregateError);
    assert.deepEqual(err.errors, [failure, cleanup]);
    return true;
  });
  assert.equal(starts, 2);
  assert.equal(deletes, 2);
});

test("an isolated run rejects a mismatched session and deletes only its own interpreter", async () => {
  const calls: string[] = [];
  const client = {
    async call(method: string, route: string) {
      if (route.endsWith("/sessions")) return session;
      if (route.endsWith("/processes")) return { id: "p", sessionId: "other" };
      calls.push(method + " " + route);
    },
  } as unknown as Client;
  await assert.rejects(runCode(client, box, true, "run", { isolated: true }), /different interpreter/);
  assert.deepEqual(calls, ["POST /toolbox/linux/processes/p/signals", "DELETE /toolbox/linux/sessions/ctx_x"]);
});
