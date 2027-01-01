import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test, type TestContext } from "node:test";
import { inspect } from "node:util";
import { SandboxClient, SandboxError, type LiveView } from "../src/index.ts";

const linux = "cafef00df00d";
const clone = "vm_7cd02f1d-731b-42c1-96aa-f3dd5cfde718";
const session = "aaaa1111-bbbb-4ccc-8ddd-eeeeeeeeeeee";

async function fixture(t: TestContext) {
  const requests: string[] = [], states: string[] = [];
  const override: Record<string, unknown> = {};
  const server = http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer client-secret");
    if (req.method === "GET") return res.end(JSON.stringify({ id: req.url!.split("/").at(-1), status: "running" }));
    assert.equal(req.method, "POST");
    const path = req.url!;
    requests.push(path);
    if (path.endsWith("/status")) return res.end(JSON.stringify({ state: states.shift() || "cancelled" }));
    if (path.endsWith("/cancel")) return res.end(JSON.stringify({ state: "cancelled" }));
    let text = "";
    for await (const chunk of req) text += chunk;
    const terminal = path.endsWith("/terminal-token");
    assert.deepEqual(JSON.parse(text), { ttl_seconds: terminal ? 600 : 90 });
    const operations = terminal ? ["terminal:pty"] : ["live:view", "live:control", "live:handoff"];
    res.end(JSON.stringify({ operations, ports: [], session_id: session, token_type: "Bearer", access_token: "vmpal_sb_private",
      expires_at: new Date(Date.now() + 30000).toISOString(), url: "https://untrusted.invalid", ...override }));
  });
  t.after(() => { server.closeAllConnections(); server.close(); });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  assert(address && typeof address === "object");
  const url = "http://127.0.0.1:" + address.port + "/v1/sandbox";
  const check = (link: LiveView, path: string) => {
    assert.equal(link.url, url + path + "/vmpal_sb_private");
    assert.doesNotMatch(JSON.stringify(link) + inspect(link, { showHidden: true }), /sb_private|client-secret/);
  };
  return { client: new SandboxClient({ url, apiKey: "client-secret" }), requests, states, override, check };
}

test("Web Terminal issues a scoped Linux link and rejects excess access", async t => {
  const { client, requests, override, check } = await fixture(t);
  const box = await client.connect(linux);
  check(await box.webTerminal(), "/terminal#" + linux);
  await assert.rejects((await client.connect(clone)).webTerminal(), SandboxError);
  for (const ttlSeconds of [0, 1.2, 3601]) await assert.rejects(box.webTerminal({ ttlSeconds }), SandboxError);
  assert.deepEqual(requests, ["/v1/sandbox/sandboxes/" + linux + "/terminal-token"]);
  override.operations = ["toolbox:exec"];
  await assert.rejects(box.webTerminal(), (e: unknown) => e instanceof SandboxError && !e.message.includes("sb_private"));
});

test("handoff waits for a confirmed return on the same host", async t => {
  const { client, requests, states, check } = await fixture(t);
  const box = await client.connect(clone);
  const path = "/v1/sandbox/sandboxes/" + clone + "/handoff";
  states.push("controlling", "returned");
  await box.requestHandoff({ timeoutSeconds: 90, onLink: async link => {
    check(link, "/live#" + clone);
    assert.deepEqual(requests, [path]);
  } });
  assert.deepEqual(requests, [path, path + "/" + session + "/status", path + "/" + session + "/status"]);
});

test("handoff cancellation, callback failure and expiry revoke only the pending session", async t => {
  const { client, requests, states, override } = await fixture(t);
  const box = await client.connect(linux);
  const controller = new AbortController();
  await assert.rejects(box.requestHandoff({ timeoutSeconds: 90, signal: controller.signal, onLink() { controller.abort(); } }),
    { name: "AbortError" });
  await assert.rejects(box.requestHandoff({ timeoutSeconds: 90, onLink() { throw new Error("delivery failed"); } }),
    /delivery failed/);
  override.expires_at = new Date(Date.now() + 150).toISOString();
  states.push("waiting");
  await assert.rejects(box.requestHandoff({ timeoutSeconds: 90, onLink() {} }));
  const path = "/v1/sandbox/sandboxes/" + linux + "/handoff/" + session + "/cancel";
  assert.equal(requests.filter(r => r === path).length, 3);
  override.expires_at = new Date(Date.now() + 30000).toISOString();
  override.ports = [80];
  await assert.rejects(box.requestHandoff({ timeoutSeconds: 90, onLink() { assert.fail("unsafe grant shared"); } }), SandboxError);
  assert.equal(requests.at(-1), path);
  override.ports = [];
  override.session_id = "../another";
  await assert.rejects(box.requestHandoff({ timeoutSeconds: 90, onLink() { assert.fail("invalid link shared"); } }), SandboxError);
});
