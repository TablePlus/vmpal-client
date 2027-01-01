import assert from "node:assert/strict";
import { once } from "node:events";
import fs from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { inspect } from "node:util";
import { test, type TestContext } from "node:test";
import { Sandbox, SandboxClient, SandboxError, type BuildOptions } from "../src/index.ts";

const imageID = "sha256:" + "a1".repeat(32);
const dockerfile = "FROM scratch\nCOPY . /app\n";
const success = JSON.stringify({ aux: { ID: imageID } });
const unix = { skip: process.platform === "win32" };
const variables = ["VMPAL_SANDBOX_SOCKET", "VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL",
  "VMPAL_SANDBOX_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"];
const saved = variables.map(key => [key, process.env[key]] as const);
test.beforeEach(() => {
  for (const key of variables) delete process.env[key];
  Sandbox.clearBuilds();
});
test.afterEach(() => {
  for (const [key, value] of saved) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  Sandbox.clearBuilds();
});

type Request = { url: URL; body: Buffer; method: string };
async function fixture(t: TestContext, settings = false) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "vp-b-"));
  const socket = path.join(directory, "engine.sock");
  const calls: Request[] = [], creates: Record<string, unknown>[] = [];
  const engine = {
    version: "vmpal", disconnect: false, closeAfterVersion: false, connections: 0, calls, creates,
    reply: (res: http.ServerResponse): void => { res.end(success); },
  };
  const api = http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer local-key");
    const base = settings ? "" : "/v1";
    if (req.method === "POST" && req.url === base + "/sandboxes") {
      const parts = [];
      for await (const part of req) parts.push(part);
      creates.push(JSON.parse(Buffer.concat(parts).toString()));
      if (engine.disconnect) { res.destroy(); return; }
    } else assert.equal(req.method + " " + req.url, "GET " + base + "/sandboxes/x");
    res.end(JSON.stringify({ id: "x", status: "running", state: "ready" }));
  });
  api.listen(0, "127.0.0.1");
  await once(api, "listening");
  const address = api.address();
  assert(address && typeof address === "object");
  const local = "http://127.0.0.1:" + address.port;
  const server = http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, undefined);
    assert.equal(req.headers.cookie, undefined);
    assert.equal(req.headers["x-registry-auth"], undefined);
    assert.equal(req.headers["x-registry-config"], undefined);
    const parts = [];
    for await (const part of req) parts.push(part);
    const body = Buffer.concat(parts);
    const url = new URL(req.url!, "http://localhost");
    calls.push({ method: req.method!, url, body });
    if (url.pathname === "/version") {
      assert.equal(req.method, "GET"); assert.equal(body.length, 0);
      if (engine.closeAfterVersion) res.setHeader("Connection", "close");
      res.end(JSON.stringify({ GitCommit: engine.version }));
    } else if (url.pathname === "/_vmpal/sandbox-api" && !settings) {
      res.end(JSON.stringify({ key: "local-key", url: local + "/v1", api: 1 }));
    } else {
      assert.equal(url.pathname, "/build");
      assert.equal(req.method, "POST");
      assert.equal(req.headers["content-type"], "application/x-tar");
      engine.reply(res);
    }
  });
  t.after(async () => {
    for (const s of [server, api]) { s.closeAllConnections(); s.close(); }
    await fs.rm(directory, { recursive: true, force: true });
  });
  server.on("connection", () => engine.connections++);
  server.listen(socket);
  await once(server, "listening");
  process.env.VMPAL_SANDBOX_SOCKET = socket;
  if (settings) {
    process.env.VMPAL_V1_API_URL = local;
    process.env.VMPAL_API_KEY = "local-key";
  }
  return engine;
}

function files(archive: Buffer): Map<string, Buffer> {
  const entries = new Map();
  let offset = 0;
  while (offset + 1024 < archive.length) {
    const header = archive.subarray(offset, offset + 512);
    const name = header.toString("utf8", 0, 100).split("\0")[0]!;
    assert.equal(header.toString("ascii", 257, 265), "ustar\0" + "00");
    assert.equal(header[156], 48);
    assert.equal(parseInt(header.toString("ascii", 100, 108), 8), 0o644);
    const sum = parseInt(header.toString("ascii", 148, 156), 8);
    assert.equal(sum, header.reduce((n, byte, i) => n + (i >= 148 && i < 156 ? 32 : byte), 0));
    const size = parseInt(header.toString("ascii", 124, 136), 8);
    entries.set(name, archive.subarray(offset + 512, offset + 512 + size));
    offset += 512 * (1 + Math.ceil(size / 512));
  }
  assert.deepEqual(archive.subarray(offset), Buffer.alloc(1024));
  return entries;
}

test("the verified socket receives an explicit USTAR context and streams UTF-8 across chunks", unix, async t => {
  const engine = await fixture(t);
  const output = "step 🚀\n";
  const frame = Buffer.from(JSON.stringify({ stream: output }) + "\r\n");
  engine.reply = res => {
    const cut = frame.indexOf("🚀") + 1;
    res.write(frame.subarray(0, cut));
    setImmediate(() => res.end(Buffer.concat([frame.subarray(cut), Buffer.from(success)])));
  };
  const chunks: string[] = [];
  const exact = "é".repeat(50);
  const result = await Sandbox.buildImage(dockerfile, { files: { "src/bin": new Uint8Array([0,255]), [exact]: "content" },
    onLog: chunk => chunks.push(chunk) });
  assert.deepEqual(engine.calls.map(c => c.url.pathname), ["/version", "/build"]);
  assert.equal(engine.connections, 1);
  const build = engine.calls[1]!;
  assert.equal(build.url.search, "?networkmode=none");
  assert.deepEqual(files(build.body), new Map([["Dockerfile", Buffer.from(dockerfile)],
    ["src/bin", Buffer.from([0,255])], [exact, Buffer.from("content")]]));
  assert.deepEqual(chunks, [output]);
  assert.equal(result.status, "ready");
  assert.equal(result.imageID, imageID);
  assert.equal(result.logs, output);
  assert(!result.truncated && result.durationMs >= 0 && result.startedAt.endsWith("Z"));
  assert.deepEqual(Sandbox.listBuilds(imageID), [result]);
  result.logs = "changed";
  Sandbox.listBuilds()[0]!.id = "edited";
  assert.equal(Sandbox.listBuilds()[0]!.logs, output);
  assert.notEqual(Sandbox.listBuilds()[0]!.id, "edited");
});

test("do not send the context on a second connection after the verified peer closes", unix, async t => {
  const engine = await fixture(t);
  engine.closeAfterVersion = true;
  await assert.rejects(Sandbox.buildImage(dockerfile, { files: { private: "fixture" } }), /connection closed/);
  assert.equal(engine.connections, 1);
  assert.deepEqual(engine.calls.map(c => c.url.pathname), ["/version"]);
  assert.equal(Sandbox.listBuilds()[0]?.status, "failed");
});

test("build and create use the original local client and platform even if callbacks change the environment", unix, async t => {
  for (const settings of [false, true]) {
    const engine = await fixture(t, settings);
    engine.reply = res => { res.end('{"stream":"done"}\n' + success); };
    const box = await Sandbox.createFromBuild(dockerfile, {
      network: "internet", platform: settings ? "linux/arm64" : undefined,
      onLog() {
        process.env.VMPAL_V1_API_URL = "http://127.0.0.1:1/v1/sandbox";
        process.env.VMPAL_API_KEY = "unrelated";
        process.env.VMPAL_SANDBOX_SOCKET = "/invalid/socket";
      },
    }, { keep: true, platform: settings ? undefined : "linux/amd64" });
    assert.equal(box.buildLogs(), "done");
    assert.equal(box.id, "x");
    assert.equal(engine.creates.length, 1);
    const create = engine.creates[0]!;
    assert.equal(create.image, imageID);
    assert.equal(create[settings ? "cpu_arch" : "platform"], settings ? "arm64" : "linux/amd64");
    const query = engine.calls[1]!.url.searchParams;
    assert.equal(query.get("platform"), settings ? "linux/arm64" : "linux/amd64");
    assert.equal(query.get("networkmode"), "default");
  }
});

test("build validation rejects invalid paths, contents, platforms and remote endpoints before I/O", unix, async t => {
  const { calls } = await fixture(t);
  for (const key of ["", "/etc", "a/../b", "./a", "a//b", "a/", "A:B", "x\\y", "n\0", "n\n", "é".repeat(51),
    "dockerfile", "DOCKERFILE/env", "Dockerfile", "name\ud800", "\udc00"]) {
    await assert.rejects(Sandbox.buildImage(dockerfile, { files: { [key]: "" } }), SandboxError);
  }
  for (const files of [{ "x/y/z": "", x: "" }, { data: new Uint8Array(16 << 20) },
    Object.fromEntries(Array.from({length:1025}, (_, i) => [i, ""]))]) {
    await assert.rejects(Sandbox.buildImage(dockerfile, { files }), SandboxError);
  }
  for (const value of [" ", "bad\0value", "1".repeat((1<<20) + 1)]) await assert.rejects(Sandbox.buildImage(value), SandboxError);
  for (const value of [{timeout:0}, {platform:"x"}, {network:"host"}, {files:[]}, {onLog:4}]) {
    await assert.rejects(Sandbox.buildImage(dockerfile, value as BuildOptions), SandboxError);
  }
  await assert.rejects(Sandbox.createFromBuild(dockerfile, {platform:"linux/amd64"}, {platform:"linux/arm64"}), /match/);
  for (const url of ["http://127.0.0.1:1/v1/sandbox", "https://remote.invalid"]) {
    process.env.VMPAL_V1_API_URL = url;
    process.env.VMPAL_API_KEY = "test";
    await assert.rejects(Sandbox.buildImage(dockerfile), /local VMPal/);
  }
  assert.equal(calls.length, 0);
});

test("refuse a foreign socket, never retry a build and preserve idempotent creation", unix, async t => {
  const engine = await fixture(t, true);
  engine.version = "foreign";
  await assert.rejects(Sandbox.buildImage(dockerfile), /not a VMPal/);
  assert.deepEqual(engine.calls.map(c => c.url.pathname), ["/version"]);
  engine.version = "vmpal";
  for (const response of ['{"error":"failed"}', '{"errorDetail":{"message":"details"}}', "bad JSON",
    '{"aux":{"ID":"sha256:12"}}', '{"stream":"no ID"}', success + '\n{"error":"failed later"}']) {
    engine.reply = res => { res.end(response); };
    await assert.rejects(Sandbox.createFromBuild(dockerfile), error => {
      assert(error instanceof SandboxError);
      assert.doesNotMatch(error.stack ?? "", /details from context|failed later|local-key|FROM scratch/);
      return true;
    });
    assert.equal(Sandbox.listBuilds()[0]!.status, "failed");
    assert.equal(Sandbox.listBuilds()[0]!.imageID, "");
  }
  assert.match(Sandbox.listBuilds()[0]!.logs, /failed later/);
  assert.equal(engine.creates.length, 0);
  engine.reply = res => { res.destroy(); };
  await assert.rejects(Sandbox.buildImage(dockerfile), SandboxError);
  engine.reply = () => {};
  await assert.rejects(Sandbox.buildImage(dockerfile, { timeout: 0.1 }), /timed out/);
  engine.reply = res => { res.end(success); };
  engine.disconnect = true;
  await assert.rejects(Sandbox.createFromBuild(dockerfile), SandboxError);
  assert.equal(engine.creates.length, 2);
  assert.deepEqual(engine.creates[0], engine.creates[1]);
  assert.equal(engine.calls.filter(c => c.url.pathname === "/build").length, 9);
});

test("bounded recent history and a UTF-8 safe 64 KiB tail", unix, async t => {
  const engine = await fixture(t, true);
  const out = "€".repeat(25000);
  engine.reply = res => { res.end(JSON.stringify({stream:out}) + '\n{"stream":"ok"}\n' + success); };
  let full = "";
  const result = await Sandbox.buildImage(dockerfile, {onLog: chunk => full += chunk});
  assert.equal(full, out + "ok");
  assert(result.truncated && result.logs.endsWith("ok") && !result.logs.includes("\ufffd"));
  assert(Buffer.byteLength(result.logs) <= 65536 && Buffer.byteLength(result.logs) > 65532);
  engine.reply = res => { res.end(success); };
  for (let i = 0; i < 20; i++) await Sandbox.buildImage(dockerfile);
  assert.equal(Sandbox.listBuilds().length, 20);
  assert.deepEqual(Sandbox.listBuilds(""), Sandbox.listBuilds());
  assert.equal(new Set(Sandbox.listBuilds().map(r => r.id)).size, 20);
  assert(!Sandbox.listBuilds().some(r => r.id === result.id));
  assert.equal(Sandbox.listBuilds("absent").length, 0);
  assert.equal((await Sandbox.create(imageID)).buildLogs(), "");
  Sandbox.clearBuilds();
  assert.deepEqual(Sandbox.listBuilds(), []);
});

test("failed builds keep explicit logs available without leaking them in inspected objects or errors", unix, async t => {
  const engine = await fixture(t, true);
  engine.reply = res => { res.end('{"errorDetail":{"message":"private-build-detail local-key"}}'); };
  const chunks: string[] = [];
  await assert.rejects(Sandbox.buildImage(dockerfile, { onLog: value => chunks.push(value) }), error => {
    assert(error instanceof SandboxError);
    assert.doesNotMatch(inspect(error), /private-build-detail|local-key|FROM scratch/);
    return true;
  });
  assert.deepEqual(chunks, ["private-build-detail [key]"]);
  const results = Sandbox.listBuilds();
  assert.equal(results[0]!.logs, chunks[0]);
  assert.doesNotMatch(inspect(results), /private-build-detail|local-key/);
});

test("client build histories stay separate and image keys are checked before the build", unix, async t => {
  const engine = await fixture(t, true);
  const options = { url: process.env.VMPAL_V1_API_URL!, apiKey: process.env.VMPAL_API_KEY! };
  const client = new SandboxClient(options);
  const other = new SandboxClient(options);
  const native = new SandboxClient({ socket: process.env.VMPAL_SANDBOX_SOCKET! });
  process.env.VMPAL_SANDBOX_SOCKET = "/invalid";
  await assert.rejects(client.createFromBuild(dockerfile, {}, { idempotencyKey: "bad key" }), /idempotencyKey/);
  await assert.rejects(native.createFromBuild(dockerfile, {}, { idempotencyKey: "native" }), /Settings or Fleet/);
  assert.equal(engine.connections, 0);
  await client.createFromBuild(dockerfile, {}, { idempotencyKey: "build-key" });
  assert.equal(engine.creates[0]!.idempotency_key, "build-key");
  assert.equal(client.listBuilds().length, 1);
  assert.deepEqual(other.listBuilds(), []);
  assert.deepEqual(Sandbox.listBuilds(), []);
  await other.buildImage(dockerfile);
  client.clearBuilds();
  assert.deepEqual(client.listBuilds(), []);
  assert.equal(other.listBuilds().length, 1);
});
