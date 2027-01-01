import assert from "node:assert/strict";
import { getEventListeners, once } from "node:events";
import http from "node:http";
import { test, type TestContext } from "node:test";
import { AuthenticationError, BadRequestError, CapacityError, ConflictError, ForbiddenError, NotFoundError,
  RateLimitError, RequestTimeoutError, Sandbox, SandboxError, ServiceUnavailableError } from "../src/index.ts";

const vars = ["VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"];
const saved = vars.map(k => [k, process.env[k]] as const);
function clear() { for (const k of vars) delete process.env[k]; }
test.beforeEach(clear);
test.afterEach(() => {
  clear();
  for (const [name, value] of saved) if (value !== undefined) process.env[name] = value;
});

type Call = { route: string; body: Record<string, any>; url: URL };
async function helper(t: TestContext, prefix: string, handle: (call: Call, response: http.ServerResponse) => unknown) {
  const calls: Call[] = [];
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url!, "http://localhost");
    assert.equal(req.headers.authorization, "Bearer original");
    assert(url.pathname.startsWith(prefix + "/"));
    const data: Buffer[] = [];
    for await (const chunk of req) data.push(chunk);
    const route = req.method + " " + url.pathname.slice(prefix.length);
    const body = data.length ? JSON.parse(Buffer.concat(data).toString()) : {};
    calls.push({ route, body, url });
    const result = handle({ route, body, url }, res);
    if (result === undefined) res.writeHead(400).end(JSON.stringify({ message: "Unexpected " + route }));
    else if (result instanceof SandboxError) res.writeHead(result.status).end(JSON.stringify({ message: result.message }));
    else if (result !== null) res.end(JSON.stringify(result));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.closeAllConnections(); server.close(); });
  const address = server.address();
  assert(address && typeof address === "object");
  process.env.VMPAL_V1_API_URL = "http://127.0.0.1:" + address.port + prefix;
  process.env.VMPAL_API_KEY = "original";
  return calls;
}

const busy = { code: "LIMIT_EXCEEDED", message: "busy", trace_id: "trace-42", retryable: true };

test("typed HTTP errors preserve status, trace ID and retry hints", async t => {
  let status = 429;
  let data: object = busy;
  const calls = await helper(t, "", (_, res) => {
    res.writeHead(status, { "Retry-After": new Date(Date.now() + 60000).toUTCString() }).end(JSON.stringify(data));
    return null;
  });
  await assert.rejects(Sandbox.create("alpine"), error => {
    assert(error instanceof CapacityError && error instanceof RateLimitError && error instanceof SandboxError);
    assert.equal(error.status, 429);
    assert.equal(error.code, busy.code);
    assert.equal(error.traceId, busy.trace_id);
    assert.equal(error.message, busy.message);
    assert(error.retryable && error.retryAfter && error.retryAfter > 55);
    return true;
  });
  assert.equal(calls.length, 1);
  for (const [httpStatus, type] of [[400, BadRequestError], [401, AuthenticationError], [403, ForbiddenError],
    [404, NotFoundError], [409, ConflictError], [504, RequestTimeoutError], [503, ServiceUnavailableError]] as const) {
    status = httpStatus;
    await assert.rejects(Sandbox.create("alpine", { capacityRetry: 2 }), type);
  }
  status = 429;
  for (data of [{ code: "SANDBOX_CAPACITY_EXHAUSTED" },
    { code: "LIMIT_EXCEEDED", message: "All sandbox slots are in use. Try again shortly." }]) {
    await assert.rejects(Sandbox.create("alpine"), CapacityError);
  }
});

test("capacity retries share a frozen payload, endpoint and key for Linux and clones", async t => {
  for (const prefix of ["", "/v1/sandbox"]) {
    let attempt = 0;
    const env = { A: "initial" };
    const calls = await helper(t, prefix, ({ route }, res) => {
      if (++attempt % 2) {
        env.A = "changed";
        res.writeHead(429, { "Retry-After": "0" }).end(JSON.stringify(busy));
        return null;
      }
      return route === "POST /sandboxes" ? { id: "x", status: "running" } : { id: "vm_x", state: "ready" };
    });
    assert.equal((await Sandbox.create("alpine", { capacityRetry: 1, env })).id, "x");
    assert.equal((await Sandbox.createFromVM("Dev", { capacityRetry: 1 })).id, "vm_x");
    assert.equal(calls.length, 4);
    assert.equal(calls[0]!.body.env.A, "initial");
    for (const i of [0, 2]) {
      assert.ok(calls[i]!.body.idempotency_key);
      assert.deepEqual(calls[i]!.body, calls[i + 1]!.body);
      assert.equal(calls[i]!.body.capacityRetry, undefined);
    }
  }
});

test("capacity retries respect cancellation, permanent quotas, budget and timeout", async t => {
  const abort = new AbortController();
  let data: object = busy;
  let wait = "3";
  const calls = await helper(t, "/v1/sandbox", ({ route }, res) => {
    res.writeHead(429, { "Retry-After": wait }).end(JSON.stringify(data));
    if (route.endsWith("/from-vm")) setTimeout(() => abort.abort(), 25);
    return null;
  });
  await assert.rejects(Sandbox.create("alpine", { capacityRetry: 1 }), { status: 429, retryAfter: 3 });
  await assert.rejects(Sandbox.create("alpine", { capacityRetry: 10, timeout: 1 }), CapacityError);
  await assert.rejects(Sandbox.createFromVM("Dev", { capacityRetry: 10, signal: abort.signal }), { name: "AbortError" });
  assert.equal(getEventListeners(abort.signal, "abort").length, 0);
  wait = "0";
  for (data of [{ ...busy, retryable: false }, { ...busy, retryable: "true" }, { ...busy, code: "PLAN_QUOTA" },
    { code: "LIMIT_EXCEEDED", message: "quota" }]) {
    await assert.rejects(Sandbox.create("alpine", { capacityRetry: 1 }), { name: "RateLimitError", retryable: false });
  }
  await assert.rejects(Sandbox.createFromVM("Dev", { capacityRetry: -1 }), /capacityRetry/);
  clear();
  await assert.rejects(Sandbox.create("alpine", { capacityRetry: 1 }), /Settings/);
  assert.equal(calls.length, 7);
});

test("persistent Linux lifecycle works on Settings and Fleet, and keeps the original key", async t => {
  for (const prefix of ["", "/v1/sandbox"]) {
    const calls = await helper(t, prefix, ({ route, url, body }) => {
      switch (route) {
        case "POST /sandboxes":
          assert.equal(body.persistent, true);
          assert.equal(body.lifecycle_policy.wake_on_request, true);
          assert.equal(body.lifecycle_policy.on_timeout, "stop");
          assert.equal(body.env.A, "1");
          return { id: "a", status: "running" };
        case "GET /sandboxes": return { sandboxes: [
          { id: "a", name: "Saved build", status: "stopped", persistent: true, lifecycle_policy: { wake_on_request: true } },
          { id: "b", status: "paused", persistent: true },
        ] };
        case "GET /sandboxes/a": return { id: "a", status: url.searchParams.get("wait") ?? "stopped" };
        case "POST /sandboxes/a/start":
        case "POST /sandboxes/a/restart":
        case "POST /sandboxes/a/stop":
        case "POST /sandboxes/a/pause":
        case "POST /sandboxes/a/resume": return { id: "a" };
        case "PATCH /sandboxes/a/lifecycle-policy":
          assert.deepEqual(body, { wake_on_request: false });
          return {};
        case "PUT /sandboxes/a/labels":
          assert.deepEqual(body, { labels: { build: "local" } });
          return {};
        case "POST /sandboxes/a/reset-idle-timer": return {};
      }
    });
    await Sandbox.create("alpine", { persistent: true, onTimeout: "stop", wakeOnRequest: true, env: { A: "1" } });
    const list = await Sandbox.list();
    assert.deepEqual(list.map(x => x.state), ["stopped", "paused"]);
    assert.equal(list[0]!.persistent, true);
    assert.equal(list[0]!.wakeOnRequest, true);
    const box = await Sandbox.connect("Saved build");
    clear();
    await box.boot();
    await box.pause();
    await box.resume();
    await box.restart();
    await box.stop();
    await box.setLifecycle({ wakeOnRequest: false });
    await box.setLabels({ build: "local" });
    await box.resetIdleTimer();
    assert.deepEqual(calls.filter(c => c.route === "GET /sandboxes/a").map(c => c.url.searchParams.get("wait")),
      ["running", "paused", "running", "running", "stopped"]);
  }
});

test("disk copies get the configured socket timeout while ordinary requests keep their limit", async t => {
  await helper(t, "", ({ route }) => {
    switch (route) {
      case "GET /sandboxes/a": return { id: "a", status: "running" };
      case "POST /sandboxes/a/fork": return { id: "copy", status: "stopped", forked_from: "a" };
      case "POST /sandboxes/a/images": return { id: "disk" };
      case "GET /images/disk": return { id: "disk", name: "build", status: "ready", disk_mib: 4096 };
    }
  });
  const box = await Sandbox.connect("a");
  const socketTimer = t.mock.method(http.ClientRequest.prototype, "setTimeout");
  for (const timeout of [3, 120, 900]) {
    await box.fork("copy", { timeout });
    const ms = socketTimer.mock.calls.at(-1)!.arguments[0];
    assert(ms > timeout * 1000 - 1000 && ms <= timeout * 1000, `socket timeout ${ms} for ${timeout}s fork`);
  }
  await box.captureImage("build");
  assert.deepEqual(socketTimer.mock.calls.slice(-2).map(call => call.arguments[0]), [600_000, 60_000]);
});

test("aborting the disk copy POST never replays the fork or deletes the source", async t => {
  const abort = new AbortController();
  const calls = await helper(t, "", ({ route }) => {
    if (route === "GET /sandboxes/a") return { id: "a", status: "running" };
    abort.abort();
    return null;
  });
  const box = await Sandbox.connect("a");
  await assert.rejects(box.fork("copy", { timeout: 900, signal: abort.signal }), { name: "AbortError" });
  assert.equal(getEventListeners(abort.signal, "abort").length, 0);
  assert.deepEqual(calls.map(call => call.route), ["GET /sandboxes/a", "POST /sandboxes/a/fork"]);
});

test("disk-only fork validates source and cleans only a failed child", async t => {
  const calls = await helper(t, "/v1/sandbox", ({ route, body }) => {
    switch (route) {
      case "GET /sandboxes/a": return { id: "a", status: "running" };
      case "POST /sandboxes/a/restart": return { id: "a", status: "stopping" };
      case "POST /sandboxes/a/fork":
        assert.equal(body.memory, false);
        return { id: body.name, status: body.name === "cold" ? "stopped" : "booting", forked_from: "a" };
      case "GET /sandboxes/bad": return { id: "bad", status: "stopped", error: "boot failed" };
      case "DELETE /sandboxes/bad": return {};
      case "GET /sandboxes/warm": return { id: "warm", status: "running" };
    }
  });
  const box = await Sandbox.connect("a");
  clear();
  await assert.rejects(box.fork("a"), /invalid fork identity/i);
  await assert.rejects(box.fork("bad"), /boot failed/);
  const cold = await box.fork("cold");
  assert.equal(cold.id, "cold");
  const warm = await box.fork("warm");
  assert.equal((await warm.info()).state, "ready");
  assert.deepEqual(calls.filter(c => c.route.startsWith("DELETE")).map(c => c.route), ["DELETE /sandboxes/bad"]);
});

test("cancellation aborts waits, leaves the source intact and cleans abandoned startups", async t => {
  let abort = new AbortController();
  const calls = await helper(t, "", ({ route, url }) => {
    switch (route) {
      case "GET /sandboxes/a":
        if (!url.searchParams.has("wait")) return { id: "a", status: "running" };
        abort.abort();
        return null;
      case "POST /sandboxes/a/stop": return { id: "a", status: "stopping" };
      case "POST /sandboxes/a/fork": return { id: "b", status: "booting", forked_from: "a" };
      case "POST /sandboxes": return { id: "b", status: "booting" };
      case "GET /sandboxes/b": abort.abort(); return null;
      case "DELETE /sandboxes/b": return {};
    }
  });
  const box = await Sandbox.connect("a");
  await assert.rejects(box.stop({ signal: AbortSignal.abort() }), { name: "AbortError" });
  assert.equal(calls.length, 1);
  for (const start of [
    (signal: AbortSignal) => box.stop({ signal }),
    (signal: AbortSignal) => box.fork("copy", { signal }),
    (signal: AbortSignal) => Sandbox.create("alpine", { persistent: true, signal }),
  ]) {
    abort = new AbortController();
    await assert.rejects(start(abort.signal), { name: "AbortError" });
    assert.equal(getEventListeners(abort.signal, "abort").length, 0);
  }
  assert.deepEqual(calls.filter(c => c.route.startsWith("DELETE")).map(c => c.route), ["DELETE /sandboxes/b", "DELETE /sandboxes/b"]);
});

test("an abort while queued cancels the request without replaying a create", async t => {
  const abort = new AbortController();
  const calls = await helper(t, "/v1/sandbox", () => { abort.abort(); return null; });
  await assert.rejects(Sandbox.create("alpine", { persistent: true, signal: abort.signal }), { name: "AbortError" });
  assert.deepEqual(calls.map(c => c.route), ["POST /sandboxes"]);
});

test("volume mount, image capture, list cursors and explicit deletion", async t => {
  const volume = { id: "vol_data", name: "data", status: "ready", type: "disk", size_gib: 4 };
  const image = { id: "disk", name: "build", status: "ready", disk_mib: 4096 };
  const calls = await helper(t, "", ({ route, body, url }) => {
    switch (route) {
      case "POST /volumes": assert.deepEqual(body, { name: "data", size_gib: 4 }); return volume;
      case "GET /volumes": return { volumes: [volume], next_cursor: url.searchParams.has("cursor") ? null : "one" };
      case "GET /volumes/data": return volume;
      case "POST /sandboxes":
        assert.deepEqual(body.volumes, [{ volume: "vol_data", mount_path: "/mnt/data" }]);
        return { id: "mounted", status: "running" };
      case "DELETE /volumes/vol_data": return new SandboxError("Volume attached", 409);
      case "DELETE /volumes/old": return {};
      case "GET /sandboxes/a": return { id: "a", status: "stopped" };
      case "POST /sandboxes/a/images": assert.deepEqual(body, { name: "build" }); return { id: "disk", status: "ready" };
      case "GET /images/disk":
      case "GET /images/build": return image;
      case "GET /images": return { images: [image], next_cursor: "loop" };
      case "DELETE /images/disk": return {};
    }
  });
  const v = await Sandbox.createVolume("data", 4);
  assert.equal(v.sizeGiB, 4);
  assert.equal((await Sandbox.getVolume("data")).id, v.id);
  assert.equal((await Sandbox.listVolumes()).length, 2);
  await Sandbox.create("alpine", { persistent: true, volumes: [{ volume: v.id, mountPath: "/mnt/data" }] });
  await assert.rejects(Sandbox.deleteVolume(v.id), { status: 409 });
  await Sandbox.deleteVolume("old");
  await assert.rejects(Sandbox.listImages(), /repeated/);
  const box = await Sandbox.connect("a");
  assert.equal((await Sandbox.getImage("build")).id, "disk");
  await Sandbox.deleteImage("disk");
  const before = calls.length;
  for (const unsafe of ["..", "/other", "search", "item%2Fname"]) await assert.rejects(Sandbox.deleteImage(unsafe));
  await assert.rejects(Sandbox.createVolume("vol_reserved"));
  await assert.rejects(Sandbox.create("alpine", { volumes: [{ volume: v.id, mountPath: "/mnt/scratch" }] }));
  assert.equal(calls.length, before);
  clear();
  assert.equal((await box.captureImage("build")).diskMiB, 4096);
});

test("delete waits for volume detachment on Settings and completion on Fleet", async t => {
  for (const prefix of ["", "/v1/sandbox"]) {
    let polls = 0;
    const calls = await helper(t, prefix, ({ route, url }, res) => {
      switch (route) {
        case "POST /sandboxes": return { id: "box", status: "running" };
        case "DELETE /sandboxes/box":
          res.writeHead(202);
          return { id: "box", status: "deleting" };
        case "GET /sandboxes/box":
          assert.equal(url.searchParams.get("wait"), "deleted");
          assert.ok(Number(url.searchParams.get("timeout_ms")) > 0);
          return { id: "box", state: "deleted", status: ++polls === 1 ? "deleting" : "deleted", error: "old startup error" };
        case "DELETE /volumes/vol_data": return polls === 2 ? {} : new SandboxError("Volume attached", 409);
      }
    });
    const box = await Sandbox.create("alpine");
    await box.delete();
    assert.equal(polls, 2);
    if (!prefix) await Sandbox.deleteVolume("vol_data");
    assert.equal(calls.filter(c => c.route === "DELETE /sandboxes/box").length, 1);
  }
});

test("delete handles synchronous replies, absent sandboxes and Fleet loss without hiding other failures", async t => {
  let code = 204;
  let result: unknown;
  const calls = await helper(t, "/v1/sandbox", ({ route }, res) => {
    if (route === "POST /sandboxes") return { id: "a", status: "running" };
    if (route === "DELETE /sandboxes/a") {
      res.writeHead(code).end();
      return null;
    }
    if (route === "GET /sandboxes/a") return result;
  });
  const box = await Sandbox.create("alpine");
  for (code of [200, 204, 404, 410]) await box.delete();
  assert.ok(!calls.some(call => call.route.startsWith("GET")));
  code = 202; // Empty accepted response still needs confirmation.
  for (result of [new SandboxError("Gone", 404), new SandboxError("Gone", 410), { id: "a", status: "lost" }]) {
    await box.delete();
  }
  result = { id: "different", status: "deleted" };
  await assert.rejects(box.delete(), /different sandbox ID/);
  result = { id: "a", status: "failed" };
  await assert.rejects(box.delete(), /failed/);
  result = { id: "a", status: "running" };
  await assert.rejects(box.delete(), /confirm deletion/);
  result = new SandboxError("Unavailable", 503);
  await assert.rejects(box.delete(), ServiceUnavailableError);
});

test("delete bounds an unresponsive wait and never replays DELETE after acceptance", async t => {
  const deadline = new AbortController();
  const calls = await helper(t, "", ({ route }) => {
    if (route === "POST /sandboxes") return { id: "a", status: "running" };
    if (route === "DELETE /sandboxes/a") return { id: "a", status: "deleting" };
    if (route === "GET /sandboxes/a") {
      deadline.abort();
      return null;
    }
  });
  const box = await Sandbox.create("alpine");
  t.mock.method(AbortSignal, "timeout", (ms: number) => {
    assert.equal(ms, 60_000);
    return deadline.signal;
  });
  await assert.rejects(box.delete(), /timed out/i);
  assert.deepEqual(calls.map(call => call.route), ["POST /sandboxes", "DELETE /sandboxes/a", "GET /sandboxes/a"]);
});

test("native and VM handles fail clearly without mutating a disk", async t => {
  await assert.rejects(Sandbox.listVolumes(), /Settings/);
  await assert.rejects(Sandbox.create("alpine", { persistent: true }), /VMPAL_API_KEY/);
  const calls = await helper(t, "", () => ({ id: "vm_clone", state: "ready", class: "vm" }));
  const clone = await Sandbox.connect("vm_clone");
  await assert.rejects(clone.stop(), /Linux image/);
  await assert.rejects(clone.fork(), /Linux image/);
  await assert.rejects(clone.captureImage("test"), /Linux image/);
  assert.equal(calls.length, 1);
});

test("deferred creation, state waits and filtered pages on Settings and Fleet", async t => {
  for (const prefix of ["", "/v1/sandbox"]) {
    const starting = { id: "a", status: "booting" };
    const ready = { id: "a", status: "running" };
    const vm = { id: "vm_b", class: "vm", state: "ready" };
    let state = ready;
    const calls = await helper(t, prefix, ({ route }) => {
      switch (route) {
        case "POST /sandboxes": return starting;
        case "POST /sandboxes/from-vm": return { ...vm, state: "creating" };
        case "GET /sandboxes/vm_b": return vm;
        case "GET /sandboxes/a": return state;
        case "GET /sandboxes/batch-wait": return { sandboxes: [vm, starting] };
        case "GET /sandboxes/search": return { sandboxes: [ready], total: 3, total_relation: "eq", next_cursor: "b" };
      }
    });
    const box = await Sandbox.create("alpine", { wait: false });
    assert.equal(calls.length, 1);
    assert.equal(calls[0]!.body.wait, undefined);
    assert.equal((await box.wait()).state, "ready");
    assert.equal(calls.at(-1)!.url.searchParams.get("wait"), "running");
    const clone = await Sandbox.createFromVM("Dev", { wait: false });
    assert.equal(calls.length, 3);
    assert.equal((await clone.wait()).id, vm.id);
    const batch = await Sandbox.batchWait(["a", "missing", vm.id], { timeout: 2 });
    assert.deepEqual(batch.map(s => s.state), ["creating", "ready"]);
    assert.deepEqual(Object.fromEntries(calls.at(-1)!.url.searchParams), { ids: "a,missing,vm_b", wait: "running", timeout_ms: "2000" });
    const page = await Sandbox.search({ q: "ci", labels: { job: "a&b" }, persistent: false, classes: "linux",
      status: ["ready", "creating"], sort: "name", order: "asc", limit: 1, cursor: "a" });
    assert.equal(page.nextCursor, "b");
    assert.equal(page.total, 3);
    assert.equal(page.sandboxes[0]!.state, "ready");
    assert.deepEqual(Object.fromEntries(calls.at(-1)!.url.searchParams), { q: "ci", labels: '{"job":"a&b"}', persistent: "false",
      class: "linux", status: "running,queued,pending,assigned,booting", sort: "name", order: "asc", limit: "1", cursor: "a" });
    state = { id: "a", status: "failed" };
    await assert.rejects(box.wait(), /failed/);
    state = { id: "b", status: "running" };
    await assert.rejects(box.wait(), /different/);
    await assert.rejects(box.wait({ signal: AbortSignal.abort() }), /abort/i);
    assert.ok(!calls.some(c => c.route.startsWith("DELETE")));
  }
});

test("lazy search keeps filters and client, handles repeated names and stops on cycles", async t => {
  for (const prefix of ["", "/v1/sandbox"]) {
    const a = { id: "a", status: "running", name: "CI & Test" };
    const vm = { id: "vm_b", state: "ready", class: "vm", name: a.name };
    const calls = await helper(t, prefix, ({ route, url }) => {
      assert.equal(route, "GET /sandboxes/search");
      const q = url.searchParams;
      if (q.get("name") === "missing") return { sandboxes: [] };
      if (q.has("name")) {
        assert.equal(q.get("name"), a.name);
        return q.has("cursor")
          ? { sandboxes: [vm, { ...a, id: "other", name: "ci & test" }] }
          : { sandboxes: [a, { ...a, id: "gone", status: "deleting" }], next_cursor: "next" };
      }
      if (q.get("cursor") === "loop") return { sandboxes: [], next_cursor: "loop" };
      assert.equal(q.get("labels"), '{"job":"build"}');
      assert.equal(q.get("status"), "running");
      assert.equal(q.get("limit"), "1");
      if (q.get("cursor") === "start") return { sandboxes: [a], next_cursor: "C+/=" };
      assert.equal(q.get("cursor"), "C+/=");
      return { sandboxes: [vm], next_cursor: null };
    });
    const labels = { job: "build" };
    const rows = Sandbox.searchAll({ labels, status: "ready", cursor: "start", limit: 1 });
    assert.equal(calls.length, 0);
    labels.job = "changed";
    process.env.VMPAL_API_KEY = "changed";
    assert.equal((await rows.next()).value.id, "a");
    assert.equal(calls.length, 1);
    assert.equal((await rows.next()).value.id, vm.id);
    assert.ok((await rows.next()).done);
    process.env.VMPAL_API_KEY = "original";
    assert.deepEqual((await Sandbox.findByName(a.name)).map(s => s.id), ["a", vm.id]);
    assert.deepEqual(await Sandbox.findByName("missing"), []);
    await assert.rejects(Sandbox.findByName(" "), /blank/);
    await assert.rejects(Sandbox.searchAll({ cursor: "loop" }).next(), /cursor/);
    await assert.rejects(Sandbox.searchAll({ signal: AbortSignal.abort() }).next(), /abort/i);
    assert.equal(calls.length, 6);
  }
});

test("invalid filters, batch IDs and timeouts fail locally", async () => {
  for (const ids of [[], ["a", "a"], ["a,b"], ["../z"], Array.from({ length: 201 }, (_, i) => String(i))])
    await assert.rejects(Sandbox.batchWait(ids), /ID/);
  await assert.rejects(Sandbox.batchWait(["a"], { timeout: Infinity }), /timeout/);
  await assert.rejects(Sandbox.search({ limit: 201 }), /Limit/);
});
