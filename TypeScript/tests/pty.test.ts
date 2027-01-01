import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test } from "node:test";
import { Client, SandboxError } from "../src/client.ts";
import { startPTY } from "../src/pty.ts";

test("terminal sends raw bytes, waits independently and resumes after lost logs", async t => {
  const prefix = "/v1/sandbox/toolbox/box/processes";
  let reads = 0, waits = 0, writes = 0;
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url!, "http://localhost");
    assert.equal(req.headers.authorization, "Bearer original");
    assert.ok(url.pathname.startsWith(prefix));
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : {};
    const json = (result: unknown) => res.end(JSON.stringify(result));
    switch (req.method + " " + url.pathname.slice(prefix.length)) {
      case "POST ":
        assert.deepEqual(body, { kind: "pty", argv: ["sh", "-i"], cwd: "/workspace/app", stdin: "open",
          timeoutMs: 1500, terminal: { cols: 100, rows: 24 } });
        json({ id: "p", state: "running" });
        break;
      case "GET /p/logs":
        assert.equal(url.searchParams.get("encoding"), "base64");
        assert.equal(url.searchParams.get("cursor"), ["0", "1", "0"][reads++]);
        if (reads === 1) json({ frames: [{ channel: "pty", data: "JCA=" }], nextCursor: "1", eof: false });
        else if (reads === 2) res.writeHead(409).end();
        else json({ frames: [{ channel: "pty", data: "AP8=" }, { channel: "pty", data: "Cg==" }],
          nextCursor: "6", eof: true, truncatedHead: true });
        break;
      case "POST /p/stdin":
        assert.deepEqual(body, { encoding: "base64", data: ["AP8K", "ZXhpdAo="][writes++] });
        res.writeHead(204).end();
        break;
      case "POST /p/resize":
        assert.deepEqual(body, { cols: 120, rows: 40 });
        res.writeHead(204).end();
        break;
      case "POST /p/signals":
        assert.deepEqual(body, { signal: "SIGKILL" });
        res.writeHead(204).end();
        break;
      case "GET /p/wait":
        assert.equal(url.searchParams.get("timeoutMs"), "25000");
        json(++waits === 1 ? { reason: "timed_out", exitCode: null, signal: null }
          : { reason: "signaled", exitCode: 137, signal: "SIGKILL" });
        break;
      case "GET /p":
        json({ state: "running" });
        break;
      default:
        res.writeHead(400).end();
    }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.close(); });
  const address = server.address();
  assert(address && typeof address === "object");
  const vars = ["VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"];
  const saved = vars.map(name => [name, process.env[name]] as const);
  t.after(() => {
    for (const [name, value] of saved) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });
  for (const name of vars) delete process.env[name];
  process.env.VMPAL_V1_API_URL = "http://127.0.0.1:" + address.port + "/v1/sandbox";
  process.env.VMPAL_API_KEY = "original";
  const p = await startPTY(new Client(), "/sandboxes/box", true, { cols: 100, cwd: "app", timeout: 1.5, argv: ["sh", "-i"] });
  process.env.VMPAL_API_KEY = "other";
  assert.equal(p.id, "p");
  assert.deepEqual(await p.read(), { data: Buffer.from("$ "), truncated: false, eof: false });
  await p.write(new Uint8Array([0, 255, 10]));
  await p.resize(120, 40);
  await p.write("exit\n");
  await p.cancel();
  assert.deepEqual(await p.wait(), { reason: "signaled", exitCode: 137, signal: "SIGKILL" });
  assert.deepEqual(await p.read(), { data: Buffer.from([0, 255, 10]), truncated: true, eof: true });
  assert.deepEqual(await p.read(), { data: Buffer.alloc(0), truncated: false, eof: true });
  assert.equal(reads, 3);
  assert.equal(writes, 2);
});

test("aborting a terminal read leaves the cursor available for a later read", async () => {
  const controller = new AbortController();
  let requests = 0;
  const client = {
    async call(method: string, route: string) {
      if (method === "POST") return { id: "p" };
      assert.equal(route, "/toolbox/box/processes/p/logs");
      if (++requests === 1) {
        controller.abort();
        return { frames: [], nextCursor: "0", eof: false };
      }
      return { frames: [{ channel: "pty", data: "YQ==" }], nextCursor: "1", eof: true };
    },
  } as unknown as Client;
  const p = await startPTY(client, "/sandboxes/box", true);
  await assert.rejects(p.read(controller.signal), { name: "AbortError" });
  assert.deepEqual((await p.read()).data, Buffer.from("a"));
});

test("PTY rejects native and cloned sandboxes, invalid sizes and malformed process IDs", async () => {
  const client = { async call() { return { id: ".." }; } } as unknown as Client;
  for (const path of ["/sandboxes/native", "/sandboxes/vm_clone"]) {
    await assert.rejects(startPTY(client, path, false), /Settings or Fleet/);
  }
  for (const opts of [{ cols: 1.5 }, { rows: 0 }, { cols: 65536 }, { timeout: -1 }, { cwd: "../" }]) {
    await assert.rejects(startPTY(client, "/sandboxes/box", true, opts), SandboxError);
  }
  await assert.rejects(startPTY(client, "/sandboxes/box", true), /Invalid sandbox or process ID/);
});
