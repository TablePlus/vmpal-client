import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test } from "node:test";
import { SandboxClient, SandboxError } from "../src/index.ts";

for (const prefix of ["", "/v1/sandbox"]) {
  test("keyed Linux desktop and separate MCP credentials " + (prefix || "local"), async t => {
    const id = "abcdef012345";
    const route = prefix + "/sandboxes/" + id;
    const calls: string[] = [];
    const server = http.createServer(async (req, res) => {
      assert.equal(req.headers.authorization, "Bearer client-secret");
      if (req.method === "GET" && req.url === route) return res.end(JSON.stringify({ id, status: "running" }));
      assert.equal(req.method, "POST");
      let text = "";
      for await (const chunk of req) text += chunk;
      const body = JSON.parse(text);
      calls.push(req.url!);
      if (req.url === route + "/computer") {
        if (body.action === "press") {
          assert(body.session);
          return res.end(JSON.stringify({ ok: true }));
        }
        return res.end(JSON.stringify({ running: body.action === "startDesktop", display: ":99", width: 1280, height: 800 }));
      }
      res.end(JSON.stringify({ token_type: "Bearer", access_token: "vmpal_sb_private", ports: [],
        operations: body.operations, expires_at: new Date(Date.now() + 30000).toISOString() }));
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    t.after(() => { server.close(); });
    const address = server.address();
    assert(address && typeof address === "object");
    const url = "http://127.0.0.1:" + address.port + prefix;
    const box = await new SandboxClient({ url, apiKey: "client-secret" }).connect(id);
    assert.equal((await box.desktopStatus()).running, false);
    assert.deepEqual(await box.startDesktop(), { running: true, display: ":99", width: 1280, height: 800 });
    await box.computer.press("Enter");
    assert.equal((await box.liveView()).url, url + "/live#" + id + "/vmpal_sb_private");
    assert.equal(calls.at(-1), route + "/desktop-token");
    await box.mcpEndpoint({ operations: ["desktop:view", "desktop:input"] });
    assert.equal(calls.at(-1), route + "/desktop-token");
    await box.mcpEndpoint();
    assert.equal(calls.at(-1), route + "/access-token");
    await assert.rejects(box.mcpEndpoint({ operations: ["desktop:view", "toolbox:fs"] }), SandboxError);
    assert.equal((await box.stopDesktop()).running, false);
  });
}
