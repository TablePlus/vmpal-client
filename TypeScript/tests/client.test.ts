import assert from "node:assert/strict";
import { once } from "node:events";
import fs from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { test, type TestContext } from "node:test";
import { fileURLToPath } from "node:url";
import { inspect } from "node:util";
import { Sandbox, SandboxClient, SandboxError, SandboxPool, type SandboxClientOptions, type CloneOptions, type GitCommit, type GitCommitResult } from "../src/index.ts";

const fixture = fileURLToPath(new URL("../package.json", import.meta.url));
const variables = ["VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY",
  "VMPAL_SANDBOX_SOCKET", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"];
const clear = () => { for (const name of variables) delete process.env[name]; };
const saved = variables.map(name => [name, process.env[name]] as const);
test.beforeEach(clear);
test.afterEach(() => {
  clear();
  for (const [name, value] of saved) if (value !== undefined) process.env[name] = value;
});

const dropConnection = Symbol("dropConnection");
type Call = { route: string; url: URL; data: Buffer };
async function host(t: TestContext, handle: (call: Call) => unknown, prefix = "") {
  const key = "fake-client-key-" + Math.random();
  const calls: Call[] = [];
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url!, "http://127.0.0.1");
    if (req.headers.authorization !== "Bearer " + key || !url.pathname.startsWith(prefix + "/")) {
      res.writeHead(401).end();
      return;
    }
    const parts: Buffer[] = [];
    for await (const part of req) parts.push(part);
    const route = req.method + " " + url.pathname.slice(prefix.length);
    const call = { route, url, data: Buffer.concat(parts) };
    calls.push(call);
    const reply = handle(call);
    if (reply === dropConnection) return res.destroy();
    if (reply === undefined) res.writeHead(400).end(JSON.stringify({ message: "Unexpected " + route }));
    else res.end(Buffer.isBuffer(reply) ? reply : JSON.stringify(reply));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.close(); });
  const address = server.address();
  assert(address && typeof address === "object");
  const url = "http://127.0.0.1:" + address.port + prefix;
  let socket: string | undefined;
  if (prefix === "/v1") {
    const dir = await fs.mkdtemp(path.join(os.tmpdir(), "vp-"));
    socket = path.join(dir, "test.sock");
    const engine = http.createServer((req, res) => {
      assert.equal(req.method + " " + req.url, "POST /_vmpal/sandbox-api");
      assert.equal(req.headers.authorization, undefined);
      res.end(JSON.stringify({ api: 1, url, key }));
    });
    engine.listen(socket);
    await once(engine, "listening");
    t.after(async () => { engine.close(); await fs.rm(dir, { recursive: true, force: true }); });
  }
  const use = () => {
    clear();
    if (socket) process.env.VMPAL_SANDBOX_SOCKET = socket;
    else {
      process.env.VMPAL_V1_API_URL = url;
      process.env.VMPAL_API_KEY = key;
    }
  };
  return { key, use, calls, url, socket };
}

const unix = { skip: process.platform === "win32" };

test("preview links stay private by default and metrics use the pinned toolbox", async t => {
  const endpoint = { port: 8000, url: "http://localhost/", public: false, created_at: "2026-11-01T12:34:00Z" };
  for (const prefix of ["", "/v1/sandbox"]) {
    const api = await host(t, ({route, data}) => {
      switch (route) {
        case "POST /sandboxes": return { id:"box", status:"running" };
        case "PUT /sandboxes/box/ports/8000": return { ...endpoint, public: JSON.parse(data.toString()).public };
        case "GET /sandboxes/box/ports": return { ports: [endpoint] };
        case "GET /sandboxes/box/ports/8000": return endpoint;
        case "GET /toolbox/box/system/metrics": return {cpuCount:2, cpuUtilization:0.5};
        case "POST /sandboxes/box/ports/8000/preview-url": return {url:endpoint.url,token:"hidden"};
        case "POST /sandboxes/box/ports/8000/signed-preview-urls": return {
          url:"http://hidden.localhost/", token:"hidden", expires_at:String(JSON.parse(data.toString()).expires_in_seconds)
        };
        case "DELETE /sandboxes/box/ports/8000":
        case "POST /sandboxes/box/signed-preview-urls/revoke": return {};
      }
    }, prefix);
    api.use();
    const b = await Sandbox.create("alpine:3.24");
    clear();
    assert.equal((await b.metrics()).cpuUtilization, 0.5);
    const p = b.ports;
    assert.equal((await p.expose(8000, {public:true})).public, true);
    const port = await p.expose(8000);
    assert.equal(port.public, false);
    assert.equal(port.createdAt, endpoint.created_at);
    assert.deepEqual(await p.get(8000),port);
    assert.deepEqual(await p.list(),[port]);
    const link = await p.previewLink(8000);
    assert.equal(link.token, "hidden");
    assert.doesNotMatch(inspect(link), /hidden/);
    const signed = await p.signedPreviewLink(8000, {expiresInSeconds:300});
    assert.equal(signed.expiresAt,"300");
    assert.doesNotMatch(inspect(signed), /hidden/);
    assert.equal((await p.signedPreviewLink(8000)).expiresAt,"60");
    await p.revokeSignedPreviewLinks();
    await p.unexpose(8000);
    const before = api.calls.length;
    for (const n of [0, -1, 1.5, NaN, 65536]) await assert.rejects(p.get(n), /Port/);
    await assert.rejects(p.signedPreviewLink(8000, {expiresInSeconds:604801}), /lifetime/);
    assert.equal(api.calls.length,before);
  }
});

const image = { id: "box", name: "Build box", class: "linux", status: "running", image_ref: "alpine",
  created_at: "2027-01-01T00:00:00Z" };

test("image creation, polling, toolbox processes and transfers stay on the original client", async t => {
  const other = await host(t, () => image, "/v1/sandbox");
  const local = await host(t, ({ route }) => {
    switch (route) {
      case "POST /sandboxes":
        other.use();
        return { ...image, status: "booting" };
      case "GET /sandboxes/box": return image;
      case "POST /toolbox/box/processes": return { id: "one", state: "running" };
      case "GET /toolbox/box/processes/one/logs": return {
        frames: [{ channel: "stdout", data: "done" }], nextCursor: "1", firstAvailableCursor: "0", eof: true,
      };
      case "GET /toolbox/box/processes/one": return { state: "terminal", exitCode: 0 };
      case "GET /toolbox/box/files/download": return Buffer.from("file contents");
      case "POST /toolbox/box/files/upload":
      case "POST /toolbox/box/files/permissions":
      case "DELETE /sandboxes/box": return {};
    }
  });
  local.use();
  const box = await Sandbox.create("alpine");
  const info = await box.info();
  assert.equal(info.class, "linux");
  assert.equal(info.created, image.created_at);
  assert.equal(info.created_at, image.created_at);
  await box.files.upload(fixture);
  assert.equal(local.calls.find(c => c.route.endsWith("/files/upload"))?.url.searchParams.get("path"), "/workspace/package.json");
  assert.equal(await box.files.readText("file"), "file contents");
  const job = await box.start("echo done");
  assert.equal((await job.wait()).stdout, "done");
  assert.ok(!inspect([box, job], { showHidden: true, depth: null }).includes(local.key));
  assert.ok(!JSON.stringify([box, job]).includes(local.key));
  await box.delete();
  assert.equal(local.calls.at(-1)?.route, "DELETE /sandboxes/box");
  assert.equal(other.calls.length, 0);
  const connected = await Sandbox.connect("box");
  await connected.delete();
  assert.deepEqual(other.calls.map(c => c.route), ["GET /sandboxes/box", "DELETE /sandboxes/box"]);
});

test("connect by name pins every page of the search and survives later invalid settings", async t => {
  const fleet = await host(t, ({ route, url }) => {
    if (route === "GET /sandboxes") {
      if (!url.searchParams.has("cursor")) {
        delete process.env.VMPAL_API_KEY;
        return { sandboxes: [], next_cursor: "two" };
      }
      return { sandboxes: [image], next_cursor: null };
    }
    if (route === "GET /sandboxes/box") return image;
    if (route === "DELETE /sandboxes/box") return {};
  }, "/v1/sandbox");
  fleet.use();
  const found = await Sandbox.connect("Build box");
  assert.equal((await found.info()).id, "box");
  await assert.rejects(Sandbox.connect("another"), /together/);
  await found.delete();
  assert.deepEqual(fleet.calls.map(c => c.route), ["GET /sandboxes", "GET /sandboxes", "GET /sandboxes/box", "DELETE /sandboxes/box"]);
});

test("VM desktop, commands and default single-file archive upload keep the original client", async t => {
  const fleet = await host(t, ({ route }) => {
    switch (route) {
      case "POST /sandboxes/from-vm": return { id: "vm_box", state: "ready", class: "vm" };
      case "POST /sandboxes/vm_box/computer": return { ok: true };
      case "POST /sandboxes/vm_box/exec": return { jobId: "job", state: "running" };
      case "GET /sandboxes/vm_box/exec/job": return { jobId: "job", state: "succeeded", exitCode: 0 };
      case "PUT /sandboxes/vm_box/archive":
      case "DELETE /sandboxes/vm_box": return {};
    }
  }, "/v1/sandbox");
  fleet.use();
  const box = await Sandbox.createFromVM("Mac", { computer: "Builder" });
  process.env.VMPAL_API_KEY = "rotated";
  await box.computer.click(2, 3);
  assert.equal((await box.exec(["true"])).ok, true);
  await box.files.upload(fixture);
  const upload = fleet.calls.at(-1)!;
  assert.equal(upload.url.searchParams.get("path"), "/workspace");
  assert.equal(upload.data.subarray(0, 100).toString().split("\0")[0], "package.json");
  await box.delete();
});

test("native holds, info and unused pool cleanup stay native after switching to Fleet", unix, async t => {
  const native = await host(t, ({ route }) => {
    if (route === "POST /sandboxes" || route === "GET /sandboxes/box") return { id: "box", state: "ready" };
    if (route === "GET /sandboxes/box/hold") return Buffer.from("ended");
    if (route === "DELETE /sandboxes/box") return {};
  }, "/v1");
  const fleet = await host(t, () => image, "/v1/sandbox");
  native.use();
  const pool = await SandboxPool.create(() => Sandbox.create("alpine"));
  fleet.use();
  await pool.close();
  assert.equal(native.calls.filter(c => c.route === "DELETE /sandboxes/box").length, 1);
  assert.equal(fleet.calls.length, 0);
});

test("unsupported clone options are rejected before starting a VM", async t => {
  const local = await host(t, () => ({}));
  local.use();
  for (const options of [{ network: "internet" }, { cpus: 8 }, { keep: true }, { source_location: "/VMs" }]) {
    await assert.rejects(Sandbox.createFromVM("Win", options as CloneOptions), SandboxError);
  }
  assert.equal(local.calls.length, 0);
});

test("environment overrides and Git changes stay on their keyed image after configuration changes", async t => {
  const author = "Dev User", email = "dev@example.com";
  const first = { hash: "a".repeat(40), author, email, timestamp: "2027-01-01T11:00:00Z", message: "Initial" };
  const latest = { ...first, hash: "B".repeat(64), timestamp: "2027-01-01T12:00:00+01:00", message: "Latest" };
  const other = await host(t, () => image);
  for (const prefix of ["", "/v1/sandbox"]) {
    const api = await host(t, ({ route, data }) => {
      switch (route) {
        case "GET /sandboxes/box": return image;
        case "POST /toolbox/box/env":
        case "POST /toolbox/box/git/add": return Buffer.alloc(0);
        case "POST /toolbox/box/git/commit":
          return { hash: JSON.parse(data.toString()).allow_empty ? latest.hash : first.hash };
        case "GET /toolbox/box/git/history": return [latest, first];
      }
    }, prefix);
    api.use();
    const b = await Sandbox.connect("box");
    other.use();
    await b.updateEnv({ MODE: "ci", EMPTY: "", GREETING: "Chào\n" }, { unset: ["OLD"] });
    await b.updateEnv({}, { unset: ["MODE"] });
    const files = ["my file.txt", "src/main.ts", "-name", "."] as const;
    await b.git.add("app", files);
    const result: GitCommitResult = await b.git.commit("app", "Initial\n\nBody", { author, email });
    const next: GitCommitResult = await b.git.commit("app", "Latest", { author, email, allowEmpty: true });
    assert.deepEqual(result, { hash: first.hash });
    assert.deepEqual(next, { hash: latest.hash });
    const history: GitCommit[] = await b.git.history("app");
    assert.deepEqual(history, [latest, first]);
    const path = "/workspace/app";
    assert.deepEqual(api.calls.slice(1).map(({ route, url, data }) =>
      [route, data.length ? JSON.parse(data.toString()) : url.searchParams.get("path")]), [
      ["POST /toolbox/box/env", { env: { MODE: "ci", EMPTY: "", GREETING: "Chào\n" }, unset: ["OLD"] }],
      ["POST /toolbox/box/env", { env: {}, unset: ["MODE"] }],
      ["POST /toolbox/box/git/add", { path, files }],
      ["POST /toolbox/box/git/commit", { path, message: "Initial\n\nBody", author, email }],
      ["POST /toolbox/box/git/commit", { path, message: "Latest", author, email, allow_empty: true }],
      ["GET /toolbox/box/git/history", path],
    ]);
  }
  assert.equal(other.calls.length, 0);
});

test("environment and Git validation rejects invalid input before making changes", async t => {
  const api = await host(t, () => image);
  api.use();
  const b = await Sandbox.connect("box");
  const envTooLarge = Object.fromEntries(Array.from({length: 9}, (_, i) => ["A" + i, "x".repeat(120000)]));
  for (const env of [{}, { "bad name": "x" }, { VMPAL_API_KEY: "value" }, { A: "\0" }, { A: "\ud800" },
                     { A: "ü".repeat(65536) }, envTooLarge]) {
    await assert.rejects(b.updateEnv(env), SandboxError);
  }
  await assert.rejects(b.updateEnv({ A: "set" }, { unset: ["A"] }), /set and unset/);
  await assert.rejects(b.updateEnv({}, { unset: ["VMPAL_KEY"] }), SandboxError);
  await assert.rejects(b.updateEnv({}, { unset: ["bad-name"] }), SandboxError);
  for (const files of [[], [""], ["../file"], ["src/../app"], ["/absolute"], ["\0"], ["x\ny"], [":(top)"]]) {
    await assert.rejects(b.git.add("app", files), SandboxError);
  }
  const who = { author: "Developer", email: "dev@example.com" };
  await assert.rejects(b.git.commit(".", " ", who), SandboxError);
  await assert.rejects(b.git.commit(".", "test\0", who), SandboxError);
  await assert.rejects(b.git.commit(".", "test", { ...who, author: "X\nY" }), SandboxError);
  await assert.rejects(b.git.commit(".", "test", { ...who, email: "<x>" }), SandboxError);
  await assert.rejects(b.git.history("../repo"), SandboxError);
  assert.equal(api.calls.length, 1);
});

test("native connections and VM clones reject toolbox Git changes and environment overrides", async t => {
  for (const prefix of unix.skip ? ["/v1/sandbox"] : ["/v1", "/v1/sandbox"]) {
    const api = await host(t, () => prefix === "/v1" ? { id: "box", state: "ready" } : { id: "vm_box", class: "vm", state: "ready" }, prefix);
    api.use();
    const b = await Sandbox.connect(prefix === "/v1" ? "box" : "vm_box");
    await assert.rejects(b.updateEnv({ A: "1" }), /Linux image/);
    await assert.rejects(b.git.add("repo", ["file"]), /Linux image/);
    await assert.rejects(b.git.commit("repo", "test", { author: "Developer", email: "dev@example.com" }), /Linux image/);
    await assert.rejects(b.git.history("repo"), /Linux image/);
    assert.equal(api.calls.length, 1);
  }
});

test("mutations are not replayed after a dropped connection", async t => {
  const api = await host(t, ({ route }) => route === "GET /sandboxes/box" ? image : dropConnection);
  api.use();
  const b = await Sandbox.connect("box");
  await assert.rejects(b.updateEnv({ MODE: "ci" }));
  await assert.rejects(b.git.add("repo", ["."]));
  await assert.rejects(b.git.commit("repo", "test", { author: "Developer", email: "dev@example.com" }));
  assert.deepEqual(api.calls.map(c => c.route), [
    "GET /sandboxes/box", "POST /toolbox/box/env", "POST /toolbox/box/git/add", "POST /toolbox/box/git/commit",
  ]);
});

test("Git rejects incomplete commit and history replies", async t => {
  const api = await host(t, ({ route }) => {
    if (route === "GET /sandboxes/box") return image;
    if (route.endsWith("/history")) return [{ hash: "1".repeat(40) }];
    return { hash: "invalid" };
  });
  api.use();
  const b = await Sandbox.connect("box");
  await assert.rejects(b.git.commit("repo", "test", { author: "Developer", email: "dev@example.com" }), /history before retrying/);
  await assert.rejects(b.git.history("repo"), /Invalid Git history/);
});

test("early native creation retains the original connection and uses native wait", unix, async t => {
  const native = await host(t, ({ route, data, url }) => {
    if (route === "POST /sandboxes") {
      const request = JSON.parse(data.toString());
      assert.equal(request.hold, true);
      assert.equal(request.wait, undefined);
      return { id: "box", state: "creating" };
    }
    if (route === "GET /sandboxes/box/hold") return Buffer.from("ended");
    if (route === "GET /sandboxes/box") {
      assert.equal(url.searchParams.get("wait"), "25");
      return { id: "box", state: "ready" };
    }
    if (route === "DELETE /sandboxes/box") return {};
  }, "/v1");
  native.use();
  const box = await Sandbox.create("alpine", { wait: false });
  clear();
  try {
    assert.ok(!native.calls.some(c => c.route === "GET /sandboxes/box"));
    assert.equal((await box.wait()).state, "ready");
    assert.ok(native.calls.some(c => c.route === "GET /sandboxes/box/hold"));
  } finally {
    await box.delete();
  }
});

test("explicit clients isolate overlapping IDs, original credentials, helpers and pool refills", async t => {
  const targets = await Promise.all(["alpha", "beta"].map(async name => {
    let count = 0;
    const row = { ...image, name };
    const api = await host(t, ({ route }) => {
      switch (route) {
        case "POST /sandboxes": return { ...row, id: "box" + ++count };
        case "GET /sandboxes/box":
        case "GET /sandboxes/box1":
        case "GET /sandboxes/box2": return { ...row, id: route.split("/").at(-1) };
        case "GET /sandboxes":
        case "GET /sandboxes/search":
        case "GET /sandboxes/batch-wait": return { sandboxes: [row], total: 1, total_relation: "eq" };
        case "GET /volumes": return { volumes: [{ id: "v1", name }] };
        case "GET /images": return { images: [{ id: "i1", name }] };
        case "GET /api-keys/current": return { id: name, context: {} };
        case "GET /secrets": return { secrets: [{ name }] };
        case "GET /toolbox/box/files/download": return Buffer.from(name);
        case "DELETE /sandboxes/box":
        case "DELETE /sandboxes/box1":
        case "DELETE /sandboxes/box2": return {};
      }
    }, name === "alpha" ? "" : "/v1/sandbox");
    const options = { url: api.url, apiKey: api.key };
    const client = new SandboxClient(options);
    options.url = "http://127.0.0.1:1";
    options.apiKey = "changed";
    return { name, client, api };
  }));
  process.env.VMPAL_API_KEY = "incomplete";
  await Promise.all(targets.map(async ({ name, client, api }) => {
    const [box, list, page, found, batch, key, volumes, images, pool] = await Promise.all([
      client.connect("box"), client.list(), client.search(), client.findByName(name), client.batchWait(["box"]),
      client.currentApiKey(), client.listVolumes(), client.listImages(), SandboxPool.create(() => client.create("alpine")),
    ]);
    try {
      assert.equal(await box.files.readText("out"), name);
      assert.equal((await box.info()).name, name);
      for (const rows of [list, page.sandboxes, found, batch, volumes, images]) assert.equal(rows[0]!.name, name);
      assert.equal(key.id, name);
      if (name === "alpha") assert.equal((await client.listProjectSecrets())[0]!.name, name);
      else await assert.rejects(client.listProjectSecrets(), /local Settings/);
      const warm = await pool.acquire();
      assert.equal((await warm.info()).name, name);
      await warm.delete();
      assert.ok(!inspect([client, box], { showHidden: true, depth: null }).includes(api.key));
      assert.ok(!JSON.stringify([client, box]).includes(api.key));
    } finally {
      await box.delete();
      await pool.close();
    }
    assert.deepEqual(api.calls.filter(c => c.route.startsWith("DELETE")).map(c => c.route).sort(),
      ["DELETE /sandboxes/box", "DELETE /sandboxes/box1", "DELETE /sandboxes/box2"]);
  }));
  assert.equal(process.env.VMPAL_API_KEY, "incomplete");
  assert.equal(process.env.VMPAL_V1_API_URL, undefined);
});

test("native clients isolate discovery and VM clone keys and ignore Daytona variables", unix, async t => {
  const uuid = "2b392b65-9d81-4acb-a1f4-168f3d9cc2b1";
  const hosts = await Promise.all(["one", "two"].map(name => host(t, ({ route, data }) => {
    if (route === "GET /sandboxes") return [{ id: name, state: "ready" }];
    if (route === "POST /sandboxes/from-vm") {
      assert.equal(JSON.parse(data.toString()).idempotency_key, uuid);
      return { id: "vm_" + name, state: "ready" };
    }
  }, "/v1")));
  process.env.DAYTONA_API_KEY = "foreign";
  process.env.DAYTONA_V2_API_URL = "http://127.0.0.1:1";
  process.env.VMPAL_SANDBOX_SOCKET = hosts[0]!.socket!;
  assert.equal((await Sandbox.list())[0]!.id, "one");
  const clients = [new SandboxClient(), new SandboxClient({ socket: hosts[1]!.socket! })];
  process.env.VMPAL_SANDBOX_SOCKET = "/invalid";
  process.env.VMPAL_API_KEY = "incomplete";
  await Promise.all(clients.map(async (client, i) => {
    const name = i ? "two" : "one";
    assert.equal((await client.list())[0]!.id, name);
    const clone = await client.createFromVM("test", { idempotencyKey: uuid });
    assert.equal(clone.id, "vm_" + name);
    await assert.rejects(client.create("image", { idempotencyKey: "one" }), /Settings or Fleet/);
    assert.equal(hosts[i]!.calls.filter(r => r.route === "POST /sandboxes").length, 0);
  }));
});

test("removed variables never supply credentials and only a complete modern pair wins", async t => {
  const api = await host(t, () => ({ sandboxes: [image] }));
  process.env.VMPAL_SANDBOX_KEY = "retired-key";
  await assert.rejects(Sandbox.list(), /VMPAL_V1_API_URL and VMPAL_API_KEY/);
  process.env.VMPAL_SANDBOX_URL = api.url;
  await assert.rejects(Sandbox.list(), /VMPAL_V1_API_URL and VMPAL_API_KEY/);
  process.env.VMPAL_V1_API_URL = api.url;
  await assert.rejects(Sandbox.list(), /together/);
  process.env.VMPAL_API_KEY = api.key;
  process.env.DAYTONA_API_KEY = "foreign";
  process.env.DAYTONA_V2_API_URL = "http://127.0.0.1:1";
  const pinned = new SandboxClient();
  assert.equal((await Sandbox.list())[0]?.id, "box");
  clear();
  assert.equal((await pinned.list())[0]?.id, "box");
  assert.equal(api.calls.length, 2);
});

test("invalid explicit options fail before discovery and never expose credentials", () => {
  const apiKey = "never-print";
  const url = "http://127.0.0.1";
  for (const options of [null, {}, { apiKey }, { url }, { url, apiKey: "" }, { url, apiKey: " " },
    { url, apiKey: apiKey + "\n" }, { url: "https://" + apiKey + "@example.test", apiKey },
    { url: url + "?key=" + apiKey, apiKey }, { url, apiKey, socket: "/tmp/socket" },
    { socket: "relative" }, { socket: "" }, { socket: "/tmp\0" }, { url, apiKey, typo: true }]) {
    assert.throws(() => new SandboxClient(options as SandboxClientOptions), error => {
      assert(error instanceof SandboxError);
      assert(!inspect(error, { showHidden: true, depth: null }).includes(apiKey));
      return true;
    });
  }
});

test("explicit idempotency keys survive retries, reject invalid input and preserve random defaults", async t => {
  const api = await host(t, ({ route }) => {
    if (api.calls.length === 1) return dropConnection;
    return route.endsWith("/from-vm") ? { id: "vm_x", state: "ready" } : image;
  });
  const client = new SandboxClient({ url: api.url, apiKey: api.key });
  const uuid = "2B392B65-9D81-4ACB-A1F4-168F3D9CC2B1";
  for (const bad of ["", "x".repeat(513), "é", "\n", "a b", "end\t", "hello\x7f", 42, null]) {
    await assert.rejects(client.create("image", { idempotencyKey: bad as string }), /idempotencyKey/);
    await assert.rejects(client.createFromVM("vm", { idempotencyKey: bad as string }), /UUID/);
  }
  await assert.rejects(client.createFromVM("vm", { idempotencyKey: "abc" }), /UUID/);
  assert.equal(api.calls.length, 0);
  const idempotencyKey = "!".repeat(511) + "~";
  await client.create("image", { idempotencyKey });
  await client.createFromVM("vm", { idempotencyKey: uuid });
  await client.create("image");
  await client.create("image");
  const keys = api.calls.map(c => JSON.parse(c.data.toString()).idempotency_key);
  assert.deepEqual(keys.slice(0, 3), [idempotencyKey, idempotencyKey, uuid]);
  assert.match(keys[3], /^[a-f0-9-]{36}$/);
  assert.notEqual(keys[3], keys[4]);
});

test("Fleet matrix keeps target order, VM selectors, nonzero exits and cleanup", async t => {
  const fleet = await host(t, ({route, data}) => {
    if (route === "POST /sandboxes/from-vm") {
      const {vm} = JSON.parse(data.toString());
      return { id: "vm_" + vm, state: "ready", class: "vm" };
    }
    if (route.endsWith("/exec")) {
      const failed = JSON.parse(data.toString()).command[0] === "cmd.exe";
      return { jobId: "job", state: failed ? "failed" : "succeeded", exitCode: failed ? 7 : 0 };
    }
    if (route.startsWith("DELETE ")) return {};
  }, "/v1/sandbox");
  fleet.use();
  await assert.rejects(Sandbox.runMatrix(["id"], [{name:"a", vm:"mac"}, {name:"a", image:"linux"}]));
  assert.equal(fleet.calls.length, 0);
  const rows = await Sandbox.runMatrix(["uname"], [
    { name: "macOS", vm: "mac", computer: "Build Mac" },
    { name: "Windows", vm: "win", command: ["cmd.exe", "/c", "exit 7"] },
  ]);
  assert.deepEqual(rows.map(row => [row.name, row.ok, row.result?.exitCode]), [["macOS",true,0],["Windows",false,7]]);
  assert.equal(fleet.calls.filter(call => call.route.startsWith("DELETE ")).length, 2);
  assert(fleet.calls.some(call => call.route.endsWith("/from-vm") && JSON.parse(call.data.toString()).computer === "Build Mac"));
});

test("Fleet build requires explicit name and network off before uploading", async t => {
  const id = "vmpal-image-12345678-1234-1234-1234-123456789abc";
  const fleet = await host(t, () => ({ id, status: "ready", logs: "COPY\n" }), "/v1/sandbox");
  fleet.use();
  const file = "FROM alpine\nCOPY marker /marker";
  await assert.rejects(Sandbox.buildImage(file));
  await assert.rejects(Sandbox.buildImage(file, { fleetName: "ci", network: "internet" }));
  assert.equal(fleet.calls.length, 0);
  const image = await Sandbox.buildImage(file, { fleetName: "ci", files: {marker:"file-data"} });
  assert.equal(image.imageID, id);
  assert.equal(fleet.calls[0]!.route, "POST /images/build");
  assert.equal(fleet.calls[0]!.url.searchParams.get("name"), "ci");
  assert(fleet.calls[0]!.data.includes("file-data"));
});

test("static matrix pins the same client across queued jobs", async t => {
  const other = await host(t, () => undefined, "/v1/sandbox");
  const first = await host(t, ({route, data}) => {
    other.use();
    if (route.endsWith("/from-vm")) return { id: "vm_" + JSON.parse(data.toString()).vm, state: "ready", class: "vm" };
    if (route.endsWith("/exec")) return { jobId: "job", state: "succeeded", exitCode: 0 };
    if (route.startsWith("DELETE ")) return {};
  }, "/v1/sandbox");
  first.use();
  const rows = await Sandbox.runMatrix(["id"], [{name:"a", vm:"mac"}, {name:"b", vm:"mac2"}], { parallelism:1 });
  assert.equal(other.calls.length, 0);
  assert(rows.every(row => row.ok));
});
