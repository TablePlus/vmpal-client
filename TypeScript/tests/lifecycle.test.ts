import assert from "node:assert/strict";
import { getEventListeners, once } from "node:events";
import http from "node:http";
import { test, type TestContext } from "node:test";
import { Sandbox, SandboxError } from "../src/index.ts";

const vars = ["VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"];
const saved = vars.map(k => [k, process.env[k]] as const);
function clear() { for (const k of vars) delete process.env[k]; }
test.beforeEach(clear);
test.afterEach(() => {
  clear();
  for (const [name, value] of saved) if (value !== undefined) process.env[name] = value;
});

type Call = { route: string; body: Record<string, any>; url: URL };
async function helper(t: TestContext, prefix: string, handle: (call: Call) => unknown) {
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
    const result = handle({ route, body, url });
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
