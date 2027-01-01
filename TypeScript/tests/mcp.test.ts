import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test, type TestContext } from "node:test";
import { inspect } from "node:util";
import { Sandbox, SandboxError, type LiveView, type LiveViewOptions, type MCPEndpoint, type MCPEndpointOptions } from "../src/index.ts";

const clone = "vm_7cd02f1d-731b-42c1-96aa-f3dd5cfde718";

async function fixture(t: TestContext, prefix = "", desktop = false) {
  const requests: unknown[] = [];
  const override: Record<string, unknown> = {};
  const server = http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer client-secret");
    if (req.method === "GET") {
      const id = req.url!.split("/").at(-1);
      return res.end(JSON.stringify({ id, status: "running" }));
    }
    const path = prefix + "/sandboxes/" + (desktop ? clone : "b");
    assert.equal(req.method, "POST");
    if (desktop && req.url === path + "/signing-key/rotate") {
      requests.push("rotated");
      return res.end("{}");
    }
    assert.equal(req.url, path + (desktop ? "/desktop-token" : "/access-token"));
    let raw = "";
    for await (const data of req) raw += data;
    const request = JSON.parse(raw);
    requests.push(request);
    res.end(JSON.stringify({ ports: [], ...request, access_token: "vmpal_sb_never-log", token_type: "Bearer",
      expires_at: new Date(Date.now() + 30000).toISOString(), url: "https://untrusted.invalid", ...override }));
  });
  const env = process.env;
  process.env = { ...env };
  t.after(() => { process.env = env; server.closeAllConnections(); server.close(); });
  for (const key of ["VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"]) {
    delete process.env[key];
  }
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  assert(address && typeof address === "object");
  const url = "http://127.0.0.1:" + address.port + prefix;
  process.env.VMPAL_V1_API_URL = url;
  process.env.VMPAL_API_KEY = "client-secret";
  return { url, requests, override };
}

for (const prefix of ["", "/v1/sandbox"]) {
  test("MCP uses the original sandbox endpoint " + (prefix || "local"), async t => {
    const { url, requests } = await fixture(t, prefix);
    const box = await Sandbox.connect("b");
    process.env.VMPAL_V1_API_URL = url + "/wrong";
    process.env.VMPAL_API_KEY = "different";
    const endpoint: MCPEndpoint = await box.mcpEndpoint();
    assert.deepEqual(requests[0], { ttl_seconds: 3600, operations: ["toolbox:exec", "toolbox:fs"], ports: [] });
    assert.equal(endpoint.url, url + "/toolbox/b/mcp");
    assert.deepEqual(endpoint.headers, { Authorization: "Bearer vmpal_sb_never-log" });
    assert.equal(endpoint.recommendedTimeoutSeconds, 660);
    assert(Date.parse(endpoint.expiresAt) > Date.now());
    assert.doesNotMatch(JSON.stringify(endpoint) + inspect(endpoint, { showHidden: true }), /never-log|client-secret/);
    await box.mcpEndpoint({ ttlSeconds: 60, operations: ["toolbox:fs"] });
    assert.deepEqual(requests[1], { ttl_seconds: 60, operations: ["toolbox:fs"], ports: [] });
  });
}

test("MCP rejects invalid options and malformed clone IDs before minting a token", async t => {
  const { requests } = await fixture(t);
  const box = await Sandbox.connect("b");
  for (const invalid of [null, { ttlSeconds: 0 }, { ttlSeconds: 1.5 }, { ttlSeconds: 3601 }, { ports: [80] },
    { operations: [] }, { operations: null }, { operations: ["toolbox"] }, { operations: ["toolbox:fs", "toolbox:fs"] }]) {
    await assert.rejects(box.mcpEndpoint(invalid as MCPEndpointOptions), SandboxError);
  }
  await assert.rejects((await Sandbox.connect("vm_example")).mcpEndpoint(), SandboxError);
  assert.equal(requests.length, 0);
});

test("MCP refuses unsafe or malformed grants without exposing credentials", async t => {
  const { override } = await fixture(t);
  const box = await Sandbox.connect("b");
  for (const bad of [{ ports: undefined }, { ports: null }, { ports: [80] }, { operations: ["toolbox:exec"] },
    { operations: ["toolbox:fs", "toolbox:exec"] }, { token_type: "Basic" }, { access_token: "vmpal_sk_never-log" },
    { access_token: "vmpal_sb_never-log\r\nx:bad" }, { expires_at: "bad" }, { expires_at: new Date(0).toISOString() },
    { expires_at: new Date(Date.now() + 3600000).toISOString() }]) {
    Object.assign(override, bad);
    await assert.rejects(box.mcpEndpoint({ ttlSeconds: 60, operations: ["toolbox:fs"] }),
      (err: unknown) => err instanceof SandboxError && !err.message.includes("never-log"));
    for (const key of Object.keys(bad)) delete override[key];
  }
});

for (const prefix of ["", "/v1/sandbox"]) {
  test("Desktop MCP and Live View issue separate credentials " + (prefix || "local"), async t => {
    const { url, requests } = await fixture(t, prefix, true);
    const box = await Sandbox.connect(clone);
    process.env.VMPAL_V1_API_URL = url + "/wrong";
    process.env.VMPAL_API_KEY = "different";
    const ep = await box.mcpEndpoint();
    assert.equal(ep.url, url + "/toolbox/" + clone + "/mcp");
    assert.deepEqual(ep.headers, { Authorization: "Bearer vmpal_sb_never-log" });
    assert.deepEqual(requests[0], { ttl_seconds: 3600, operations: ["desktop:view", "desktop:input"] });
    await box.mcpEndpoint({ ttlSeconds: 60, operations: ["desktop:view"] });
    assert.deepEqual(requests[1], { ttl_seconds: 60, operations: ["desktop:view"] });
    const link: LiveView = await box.liveView();
    assert.deepEqual(requests[2], { ttl_seconds: 600, operations: ["live:view"] });
    assert.equal(link.url, url + "/live#" + clone + "/vmpal_sb_never-log");
    assert(Date.parse(link.expiresAt) > Date.now());
    assert.doesNotMatch(JSON.stringify(link) + inspect(link, { showHidden: true }), /never-log|client-secret/);
    await box.liveView({ ttlSeconds: 90, control: true });
    assert.deepEqual(requests[3], { ttl_seconds: 90, operations: ["live:view", "live:control"] });
    await box.rotateSigningKey();
    assert.equal(requests[4], "rotated");
  });
}

test("Desktop credentials reject malformed options, elevated grants and cross-use", async t => {
  const { requests, override } = await fixture(t, "", true);
  const box = await Sandbox.connect(clone);
  for (const invalid of [null, { ttlSeconds: 0 }, { ttlSeconds: 1.2 }, { ttlSeconds: 3601 },
    { control: "false" }, { control: 1 }, { operations: ["desktop:view"] }]) {
    await assert.rejects(box.liveView(invalid as LiveViewOptions), SandboxError);
  }
  for (const operations of [[], ["live:view"], ["desktop:input"], ["toolbox:exec"], ["desktop:view", "desktop:view"]]) {
    await assert.rejects(box.mcpEndpoint({ operations } as MCPEndpointOptions), SandboxError);
  }
  await assert.rejects(box.createAccessToken(), SandboxError);
  await assert.rejects((await Sandbox.connect("linux")).liveView(), SandboxError);
  assert.equal(requests.length, 0);
  for (const bad of [{ ports: undefined }, { ports: [80] }, { operations: ["live:view", "live:control"] },
    { operations: ["desktop:view"] }, { access_token: "vmpal_sb_bad?query" }, { expires_at: new Date(0).toISOString() }]) {
    Object.assign(override, bad);
    await assert.rejects(box.liveView(), (err: unknown) => err instanceof SandboxError && !err.message.includes("never-log"));
    for (const key of Object.keys(bad)) delete override[key];
  }
  override.operations = ["desktop:view", "desktop:input"];
  await assert.rejects(box.mcpEndpoint({ operations: ["desktop:view"] }), SandboxError);
});
