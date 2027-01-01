import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test } from "node:test";
import { Sandbox, SandboxError } from "../src/index.ts";

test("Git uses the original client and never sends unsupported clone requests", async t => {
  const calls: unknown[] = [];
  const server = http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer git-test");
    const url = new URL(req.url!,"http://127.0.0.1");
    if (url.pathname.startsWith("/sandboxes/")) {
      res.end(JSON.stringify({ id: url.pathname.split("/").pop(), status: "running" }));
      return;
    }
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(chunk);
    calls.push([req.method + " " + url.pathname, req.method === "GET" ? url.searchParams.get("path") : JSON.parse(Buffer.concat(chunks).toString())]);
    if (url.pathname === "/toolbox/box/git/status") {
      res.end('{"currentBranch":"main","ahead":0,"behind":1,"branchPublished":true,"fileStatus":[{"name":"new","staging":"?","worktree":"?","extra":""}]}');
    } else res.end();
  });
  server.listen(0,"127.0.0.1");
  await once(server,"listening");
  const address = server.address();
  assert(address && typeof address === "object");
  const old = process.env;
  process.env = { ...old, VMPAL_V1_API_URL:"http://127.0.0.1:"+address.port, VMPAL_API_KEY:"git-test" };
  for (const key of ["VMPAL_SANDBOX_URL","VMPAL_SANDBOX_KEY","DAYTONA_V2_API_URL","DAYTONA_API_KEY"]) delete process.env[key];
  t.after(() => { process.env = old; server.close(); });
  const {git} = await Sandbox.connect("box");
  const vm = await Sandbox.connect("vm_copy");
  delete process.env.VMPAL_V1_API_URL;
  await git.init("source");
  await git.clone("source",{path:"copy",branch:"main",depth:1});
  await git.clone("https://example.org/repo",{path:"other",commitId:"abcdef12"});
  const status = await git.status("copy");
  assert.equal(status.currentBranch,"main");
  assert.equal(status.fileStatus[0]?.name,"new");
  await assert.rejects(git.clone("source",{path:"../copy"}),SandboxError);
  await assert.rejects(git.clone("https://user:fake@example.org/repo",{path:"other"}),SandboxError);
  await assert.rejects(git.clone("source",{path:"copy",branch:"main",commitId:"abcdef12"}),SandboxError);
  await assert.rejects(vm.git.status("."),/Linux image/);
  assert.deepEqual(calls,[
    ["POST /toolbox/box/git/init",{path:"/workspace/source"}],
    ["POST /toolbox/box/git/clone",{url:"/workspace/source",path:"/workspace/copy",branch:"main",depth:1}],
    ["POST /toolbox/box/git/clone",{url:"https://example.org/repo",path:"/workspace/other",commit_id:"abcdef12"}],
    ["GET /toolbox/box/git/status","/workspace/copy"],
  ]);
});
