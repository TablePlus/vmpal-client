import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test } from "node:test";
import { inspect } from "node:util";
import { Sandbox, SandboxError } from "../src/index.ts";

for (const prefix of ["", "/v1/sandbox"]) {
  test("Git, signed files and TCP listeners on " + (prefix ? "Fleet" : "local Settings"), async t => {
    const calls = new Map<string, Record<string, unknown>>();
    const server = http.createServer(async (req, res) => {
      const url = new URL(req.url!, "http://localhost");
      if (!url.pathname.startsWith(prefix + "/") || req.headers.authorization !== "Bearer fake") {
        res.writeHead(401).end();
        return;
      }
      const route = req.method + " " + url.pathname.slice(prefix.length).replace(/^\/toolbox\/box\//, "/");
      const parts: Buffer[] = [];
      for await (const part of req) parts.push(part);
      const data = parts.length ? JSON.parse(Buffer.concat(parts).toString()) : Object.fromEntries(url.searchParams);
      calls.set(route, data);
      const reply = (value: unknown) => { res.end(JSON.stringify(value)); };
      switch (route) {
        case "GET /sandboxes/box": return reply({ id: "box", status: "running" });
        case "GET /git/branches": return reply({ branches: ["main"] });
        case "DELETE /git/branches": res.writeHead(204).end(); return;
        case "GET /git/remotes": return reply({ remotes: [{ name: "origin", url: "/r" }] });
        case "GET /git/config": return reply({ value: "" });
        case "GET /port": return reply({ ports: [8080] });
        case "GET /port/3000/in-use": return reply({ isInUse: false });
        case "POST /files/replace": return reply([
          { file: data.files[0], success: true, error: null }, { file: data.files[1], success: false, error: "missing" },
        ]);
        case "POST /sandboxes/box/files/sign": return reply({ ...data, signature: "private_sig", url: "https://wrong.invalid" });
        default: res.end();
      }
    });
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    const address = server.address();
    assert(address && typeof address === "object");
    const base = "http://127.0.0.1:" + address.port + prefix;
    const old = process.env;
    process.env = { ...old, VMPAL_V1_API_URL: base, VMPAL_API_KEY: "fake" };
    for (const k of ["VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"]) delete process.env[k];
    t.after(() => { process.env = old; server.closeAllConnections(); server.close(); });
    const { git, files, ports } = await Sandbox.connect("box");
    process.env = old;
    assert.deepEqual(await git.listBranches("app"), ["main"]);
    await git.createBranch("app", "review");
    await git.checkoutBranch("app", "main");
    await git.deleteBranch("app", "review", { force: true });
    await git.addRemote("app", "origin", "/r");
    assert.deepEqual(await git.listRemotes("app"), [{ name: "origin", url: "/r" }]);
    await git.pull("app", { branch: "main" });
    await git.push("app", { setUpstream: true, username: "alice", password: "fake" });
    await git.reset("app", { files: ["README"] });
    await git.restore("app", ["README"], { source: "HEAD", staged: true });
    assert.equal(await git.getConfig("user.name"), "");
    await git.setConfig("user.name", "", { path: "app" });
    assert.equal(calls.get("POST /git/branches")?.name, "review");
    assert.equal(calls.get("POST /git/checkout")?.branch, "main");
    assert.equal(calls.get("DELETE /git/branches")?.force, true);
    assert.equal(calls.get("POST /git/push")?.setUpstream, true);
    assert.equal(calls.get("POST /git/restore")?.source, "HEAD");
    assert.deepEqual(calls.get("POST /git/config"), { key: "user.name", scope: "local", path: "/workspace/app", value: "" });
    await files.chmod("run", { mode: "0755", owner: "alice" });
    assert.equal(calls.get("POST /files/permissions")?.mode, "0755");
    const rows = await files.replace(["a", "b"], ".*", "");
    assert.equal(rows[1]?.error, "missing");
    assert.equal(calls.get("POST /files/replace")?.newValue, "");
    for (const link of [await files.presignedDownloadUrl("a & b"), await files.presignedUploadUrl("a & b")]) {
      const operation = link.method === "GET" ? "download" : "upload";
      assert(link.url.startsWith(base + "/toolbox/box/files/" + operation + "?"));
      assert.equal(new URL(link.url).searchParams.get("path"), "/workspace/a & b");
      assert(!inspect(link).includes("private_sig"));
    }
    assert.deepEqual(await ports.listListening(), [8080]);
    assert.equal(await ports.isInUse(3000), false);
    calls.clear();
    await assert.rejects(git.deleteBranch(".", "--all"), SandboxError);
    await assert.rejects(git.restore(".", ["../x"]), SandboxError);
    await assert.rejects(git.reset(".", { files: [] }), SandboxError);
    await assert.rejects(git.getConfig("user.name", { scope: "local" }), SandboxError);
    await assert.rejects(git.addRemote(".", "r", "https://user:pass@example.org/project"), SandboxError);
    await assert.rejects(files.chmod("run", { mode: "888" }), SandboxError);
    await assert.rejects(files.replace(["a", "./a"], "a", ""), SandboxError);
    await assert.rejects(files.presignedUploadUrl("file", { expiresInSeconds: 0 }), SandboxError);
    await assert.rejects(ports.isInUse(0), SandboxError);
    assert.equal(calls.size, 0);
  });
}
