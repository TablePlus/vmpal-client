import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test, type TestContext } from "node:test";
import { fileURLToPath } from "node:url";
import { inspect } from "node:util";
import { Sandbox, SandboxError, SandboxPool, type CloneOptions, type GitCommit, type GitCommitResult } from "../src/index.ts";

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
  const use = () => {
    clear();
    const native = prefix === "/v1";
    process.env[native ? "VMPAL_SANDBOX_URL" : "VMPAL_V1_API_URL"] = "http://127.0.0.1:" + address.port + prefix;
    process.env[native ? "VMPAL_SANDBOX_KEY" : "VMPAL_API_KEY"] = key;
  };
  return { key, use, calls };
}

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

test("native holds, info and unused pool cleanup stay native after switching to Fleet", async t => {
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
  for (const prefix of ["/v1", "/v1/sandbox"]) {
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
