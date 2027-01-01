import assert from "node:assert/strict";
import { once } from "node:events";
import fs from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { test, type TestContext } from "node:test";
import { SandboxClient, type TransferOptions } from "../src/index.ts";
import { packBuild } from "../src/tar.ts";

const payload = Buffer.alloc(1_000_001, 65);
const archive = packBuild(new Map([["source", payload]]));
const stopped = new Error("Stopped by caller");

async function fixture(t: TestContext) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "vp-transfer-"));
  const source = path.join(dir, "source"), folder = path.join(dir, "tree"), destination = path.join(dir, "output");
  await fs.mkdir(folder);
  await fs.writeFile(source, payload);
  await fs.writeFile(path.join(folder, "source"), payload);
  const requests: string[] = [], uploads: Buffer[] = [], cleanup: string[] = [];
  const hooks = { stall: "", onStall: () => {} };
  const server = http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer transfer-test");
    const url = new URL(req.url!, "http://localhost");
    const route = req.method + " " + url.pathname;
    requests.push(route);
    const file = url.searchParams.get("path") ?? "";
    if (route === hooks.stall) {
      hooks.onStall();
      return;
    }
    const reply = (data: unknown) => res.end(JSON.stringify(data));
    if (route === "GET /sandboxes/box") return reply({ id: "box", status: "running" });
    if (route === "GET /sandboxes/vm_copy") return reply({ id: "vm_copy", class: "vm", state: "ready" });
    if (route === "GET /toolbox/box/files/info") return reply({ isDir: file.endsWith("/tree"), permissions: "0644" });
    if (route === "GET /toolbox/box/files/download") {
      return res.end(file.startsWith("/tmp/") ? archive : file.endsWith("/empty") ? Buffer.alloc(0) : payload);
    }
    if (route === "GET /sandboxes/vm_copy/archive") return res.end(archive);
    if (route === "DELETE /toolbox/box/files") cleanup.push(file);
    if (route === "POST /toolbox/box/files/upload" || route === "PUT /sandboxes/vm_copy/archive") {
      const parts: Buffer[] = [];
      try { for await (const part of req) parts.push(part); }
      catch { return; } // Expected when the client aborts the stream.
      const body = Buffer.concat(parts);
      uploads.push(req.method === "PUT" ? body : body.subarray(body.indexOf("\r\n\r\n") + 4, body.lastIndexOf("\r\n--")));
    }
    if (route === "POST /toolbox/box/processes") {
      if (hooks.stall.endsWith("/logs")) return reply({ id: "tar", state: "running" });
      return reply({ id: "tar", state: "terminal", exitCode: 0,
        logs: { frames: [], nextCursor: "0", firstAvailableCursor: "0", eof: true } });
    }
    reply({});
  });
  t.after(async () => {
    server.closeAllConnections();
    server.close();
    await fs.rm(dir, { recursive: true, force: true });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const addr = server.address();
  assert(addr && typeof addr === "object");
  const client = new SandboxClient({ url: "http://127.0.0.1:" + addr.port, apiKey: "transfer-test" });
  const files = (await client.connect("box")).files;
  const vm = (await client.connect("vm_copy")).files;
  requests.length = 0;
  return { files, vm, source, folder, destination, requests, uploads, cleanup, hooks, dir };
}

function cumulative(events: number[], total: number) {
  assert(events.length > 1);
  let previous = 0;
  for (const value of events) {
    assert(value > previous);
    previous = value;
  }
  assert.equal(previous, total);
}

test("file and directory progress counts payload and archive bytes without multipart headers", async t => {
  const { files, vm, source, folder, destination, uploads, cleanup } = await fixture(t);
  for (const [api, from] of [[files, source], [files, folder], [vm, source], [vm, folder]] as const) {
    const events: number[] = [];
    await api.upload(from, "/workspace", { onProgress: n => events.push(n) });
    cumulative(events, uploads.at(-1)!.length);
    if (api === files && from === source) assert.deepEqual(uploads.at(-1), payload);
    else assert.ok(uploads.at(-1)!.length > payload.length);
  }
  for (const [api, from] of [[files, "source"], [files, "tree"], [vm, "source"]] as const) {
    const events: number[] = [];
    await api.download(from, destination, { onProgress: n => events.push(n) });
    cumulative(events, api === files && from === "source" ? payload.length : archive.length);
    assert.deepEqual(await fs.readFile(from === "tree" ? path.join(destination, "source") : destination), payload);
    await fs.rm(destination, { recursive: true });
  }
  assert.equal(cleanup.length, 2);
  assert.notEqual(cleanup[0], cleanup[1]);
  for (const file of cleanup) assert.match(file, /^\/tmp\/vmpal-[0-9a-f-]+\.tar$/);
  await fs.writeFile(source, "");
  const empty: number[] = [];
  await files.upload(source, "empty", { onProgress: n => empty.push(n) });
  await files.download("empty", destination, { onProgress: n => empty.push(n) });
  assert.deepEqual(empty, [0, 0]);
});

test("pre-aborted transfers and invalid progress callbacks make no requests", async t => {
  const { files, source, destination, requests } = await fixture(t);
  const signal = AbortSignal.abort(stopped);
  await assert.rejects(files.upload("missing", "/workspace", { signal }), error => error === stopped);
  await assert.rejects(files.download("missing", destination, { signal }), error => error === stopped);
  await assert.rejects(files.upload(source, "target", { onProgress: true } as unknown as TransferOptions), /onProgress/);
  assert.deepEqual(requests, []);
});

test("aborted streams and progress exceptions discard staged results and clean up guest tar files", async t => {
  const { files, vm, source, folder, destination, cleanup, requests, dir } = await fixture(t);
  await fs.writeFile(destination, "original");
  for (const fail of ["stop", "throw"]) {
    for (const [api, from] of [[files, source], [files, folder], [vm, folder]] as const) {
      for (const action of ["download", "upload"]) {
        const abort = new AbortController();
        const events: number[] = [];
        const options: TransferOptions = {
          signal: abort.signal,
          onProgress(n) {
            events.push(n);
            if (fail === "throw") throw stopped;
            abort.abort(stopped);
          },
        };
        const run = action === "upload" ? api.upload(from, "/workspace", options) :
          api.download(path.basename(from), destination, options);
        await assert.rejects(run, err => err === stopped);
        assert.equal(events.length, 1);
        assert.ok(events[0]! < payload.length);
        assert.equal(await fs.readFile(destination, "utf8"), "original");
        assert.deepEqual((await fs.readdir(dir)).sort(), ["output", "source", "tree"]);
      }
    }
  }
  assert.equal(cleanup.length, 4);
  assert.equal(requests.filter(r => r.endsWith("/permissions") || r.endsWith("/folder")).length, 0);
});

test("abort interrupts blocked requests and cancels a running tar command before deleting the archive", { timeout: 5000 }, async t => {
  const { files, destination, requests, cleanup, hooks, dir } = await fixture(t);
  for (const route of ["GET /toolbox/box/files/info", "GET /toolbox/box/files/download", "GET /toolbox/box/processes/tar/logs"]) {
    const abort = new AbortController();
    hooks.stall = route;
    hooks.onStall = () => abort.abort(stopped);
    await assert.rejects(files.download(route.endsWith("/logs") ? "tree" : "source", destination, { signal: abort.signal }),
      error => error === stopped);
    assert.deepEqual((await fs.readdir(dir)).sort(), ["source", "tree"]);
  }
  assert.deepEqual(requests.slice(-2), ["POST /toolbox/box/processes/tar/signals", "DELETE /toolbox/box/files"]);
  assert.equal(cleanup.length, 1);
});
