import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test, type TestContext } from "node:test";
import { inspect } from "node:util";
import { Sandbox, SandboxError } from "../src/index.ts";

const keys = ["VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"];
const saved = keys.map(k => [k, process.env[k]] as const);
test.beforeEach(() => { for (const key of keys) delete process.env[key]; });
test.afterEach(() => {
  for (const [key, value] of saved) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
});

async function helper(t: TestContext, prefix = "", tags?: string[]) {
  const calls: { route: string; tag?: string; body: string }[] = [];
  const server = http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer original");
    assert(req.url!.startsWith(prefix + "/"));
    const route = req.method + " " + req.url!.slice(prefix.length);
    const tag = req.headers["if-match"];
    let body = "";
    for await (const data of req) body += data.toString();
    calls.push({ route, tag, body });
    const send = (data: unknown) => res.end(JSON.stringify(data));
    const meta = { name: "A", kind: "secret", allowed_domains: ["api.example.com"], value: "never-log" };
    if (tag === '"network-0"') {
      res.writeHead(412);
      return send({ message: "never-log" });
    }
    switch (route) {
      case "GET /api-keys/current": return send({ id: "client", context: {}, api_key: "never-log" });
      case "GET /sandboxes/b": return send({ id: "b", status: "running" });
      case "POST /sandboxes/b/access-token": return send({ access_token: "never-log", token_type: "Bearer", operations: [], ports: [] });
      case "POST /sandboxes/b/signing-key/rotate":
      case "DELETE /secrets/A": return res.writeHead(204).end();
      case "PUT /secrets/A":
      case "GET /secrets/A": return send(meta);
      case "GET /secrets": return send({ secrets: [meta], next_cursor: "A" });
      case "GET /secrets?cursor=A": return send({ secrets: [{ ...meta, name: "B" }] });
      case "PUT /secrets/B": return res.writeHead(307, { location: "/unexpected" }).end('{"message":"never-log"}');
      case "GET /sandboxes/b/network-policy":
      case "PUT /sandboxes/b/network-policy":
        if (tags?.length) res.setHeader("ETag", tags);
        if (!tags) res.setHeader("ETag", tag ? '"network-2"' : '"network-1"');
        return send({ desired: { block_all: true, allow_domains: ["api.example.com"] }, applied: null,
          desired_revision: 1, applied_revision: 1, status: "applied" });
      case "GET /sandboxes/b/secrets":
      case "PUT /sandboxes/b/secrets":
        res.setHeader("ETag", tag ? '"secrets-2"' : '"secrets-1"');
        return send({ bindings: [{ name: "A", env: "OTHER" }], secrets: ["A"], desired_revision: 1, applied_revision: 1, status: "applied" });
      default: return res.writeHead(400).end();
    }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.closeAllConnections(); server.close(); });
  const address = server.address();
  assert(address && typeof address === "object");
  const url = "http://127.0.0.1:" + address.port;
  process.env.VMPAL_V1_API_URL = url + prefix;
  process.env.VMPAL_API_KEY = "original";
  return { url, calls };
}

test("Settings and Fleet keep the original sandbox client and use separate ETags", async t => {
  for (const prefix of ["", "/v1/sandbox"]) {
    const { url, calls } = await helper(t, prefix);
    const info = await Sandbox.currentApiKey();
    assert.equal(info.id, "client");
    assert.doesNotMatch(inspect(info), /never-log/);
    const box = await Sandbox.connect("b");
    process.env.VMPAL_V1_API_URL = url + "/wrong";
    process.env.VMPAL_API_KEY = "different";
    const token = await box.createAccessToken({ ttlSeconds: 600, operations: [], ports: [] });
    assert.equal(token.accessToken, "never-log");
    assert.doesNotMatch(inspect(token) + JSON.stringify(token), /never-log/);
    assert.deepEqual(JSON.parse(calls.at(-1)!.body), { ttl_seconds: 600, operations: [], ports: [] });
    await box.rotateSigningKey();
    const current = await box.getNetworkPolicy();
    assert.equal(current.desired?.blockAll, true);
    const updated = await box.updateNetworkPolicy({ blockAll: true, allowDomains: [] }, { ifMatch: current.etag });
    assert.equal(calls.at(-1)!.tag, '"network-1"');
    assert.deepEqual(JSON.parse(calls.at(-1)!.body), { block_all: true, allow_domains: [] });
    await box.resetNetworkPolicy({ ifMatch: updated.etag });
    assert.equal(calls.at(-1)!.body, "null");
    assert.equal(calls.at(-1)!.tag, '"network-2"');
    const before = calls.length;
    await assert.rejects(box.resetNetworkPolicy({ ifMatch: '"network-0"' }), (error: SandboxError) =>
      error.status === 412 && !inspect(error).includes("never-log"));
    assert.equal(calls.length, before + 1);
    const bindings = await box.getSecrets();
    assert.equal(bindings.bindings[0]!.env, "OTHER");
    const names = ["A", { name: "B", env: "ALIAS" }];
    const attached = await box.replaceSecrets(names, { ifMatch: bindings.etag });
    assert.equal(calls.at(-1)!.tag, '"secrets-1"');
    assert.deepEqual(JSON.parse(calls.at(-1)!.body), { secrets: names });
    await box.replaceSecrets([], { ifMatch: attached.etag });
    assert.deepEqual(JSON.parse(calls.at(-1)!.body), { secrets: [] });
    const count = calls.length;
    for (const ifMatch of ["*", "", 'W/"x"', '"a","b"', '"x"\r\nHost: other']) {
      await assert.rejects(box.resetNetworkPolicy({ ifMatch }), SandboxError);
    }
    await assert.rejects(box.createAccessToken({ ttlSeconds: 0 }), SandboxError);
    await assert.rejects(box.createAccessToken({ ports: [65536] }), SandboxError);
    assert.equal(calls.length, count);
  }
});

test("local secret metadata, pagination and no credential writes to Fleet or redirects", async t => {
  const { url, calls } = await helper(t);
  const opts = { allowedDomains: ["api.example.com"] };
  const meta = await Sandbox.setProjectSecret("A", "never-log", opts);
  assert.deepEqual(JSON.parse(calls.at(-1)!.body), { value: "never-log", allowed_domains: opts.allowedDomains });
  assert.equal(meta.name, "A");
  assert.doesNotMatch(inspect(meta), /never-log/);
  assert.deepEqual(await Sandbox.getProjectSecret("A"), meta);
  assert.deepEqual((await Sandbox.listProjectSecrets()).map(s => s.name), ["A", "B"]);
  await Sandbox.deleteProjectSecret("A");
  await assert.rejects(Sandbox.setProjectSecret("B", "never-log", opts),
    (e: SandboxError) => e.status === 307 && !inspect(e).includes("never-log"));
  await assert.rejects(Sandbox.deleteProjectSecret("../A"), SandboxError);
  for (const address of [url + "/v1/sandbox", url + "/other", "https://fleet.invalid"]) {
    process.env.VMPAL_V1_API_URL = address;
    await assert.rejects(Sandbox.setProjectSecret("A", "never-log", opts), SandboxError);
  }
  assert.equal(calls.length, 6);
});

test("policy reads reject missing and duplicate ETags", async t => {
  for (const tags of [[], ['"network-1"', '"network-2"']]) {
    await helper(t, "", tags);
    const box = await Sandbox.connect("b");
    await assert.rejects(box.getNetworkPolicy(), SandboxError);
  }
});
