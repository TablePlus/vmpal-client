import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test, type TestContext } from "node:test";
import { Sandbox, SandboxError, type FileEvent } from "../src/index.ts";

type Call = { route: string; url: URL; data: Buffer; contentType?: string };
async function setup(t: TestContext, handle: (call: Call, res: http.ServerResponse) => unknown) {
  const server = http.createServer(async (req,res) => {
    const url = new URL(req.url!, "http://127.0.0.1");
    if (req.headers.authorization !== "Bearer test-only") return void res.writeHead(401).end();
    if (url.pathname === "/v1/sandbox/sandboxes/box") return void res.end('{"id":"box","status":"running"}');
    if (url.pathname === "/v1/sandbox/sandboxes/vm_copy") return void res.end('{"id":"vm_copy","state":"ready"}');
    const parts: Buffer[] = [];
    for await (const chunk of req) parts.push(chunk);
    const route = req.method + " " + url.pathname.replace(/^\/v1\/sandbox\/toolbox\/box\//, "/");
    const value = handle({route,url,data:Buffer.concat(parts),contentType:req.headers["content-type"]},res);
    if (!res.headersSent) {
      if (value === undefined) res.writeHead(400).end(JSON.stringify({message:"Unexpected " + route}));
      else res.end(JSON.stringify(value));
    }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  assert(address && typeof address === "object");
  const old = process.env;
  process.env = { ...old, VMPAL_V1_API_URL: "http://127.0.0.1:" + address.port + "/v1/sandbox", VMPAL_API_KEY: "test-only" };
  for (const name of ["VMPAL_SANDBOX_URL","VMPAL_SANDBOX_KEY","DAYTONA_V2_API_URL","DAYTONA_API_KEY"]) delete process.env[name];
  t.after(() => { process.env = old; server.closeAllConnections(); server.close(); });
  return (await Sandbox.connect("box")).files;
}

test("metadata, directories and literal search target the keyed Linux toolbox", async t => {
  const info = { path: "/workspace/test file", name: "test file", size: 17, permissions: "0644" };
  const files = await setup(t, ({ route, url }, res) => {
    const params = url.searchParams;
    if (route !== "POST /files/move") assert.equal(params.get("path"), "/workspace/test file");
    switch (route) {
      case "GET /files": assert.equal(params.get("depth"), "2"); return [info];
      case "GET /files/info": return info;
      case "POST /files/folder": res.writeHead(201).end(); break;
      case "POST /files/move":
        assert.equal(params.get("source"), "/workspace/test file");
        assert.equal(params.get("destination"), "/tmp/next");
        res.end();
        break;
      case "DELETE /files": assert.equal(params.get("recursive"), "true"); res.writeHead(204).end(); break;
      case "GET /files/find":
        assert.equal(params.get("pattern"), "a+b & c");
        return { items: [{ file: "x", line: 3, content: "a+b & c" }], skipped: ["y"] };
      case "GET /files/search":
        assert.equal(params.get("pattern"), "*.ts");
        return { files: ["x.ts"], skipped: [] };
    }
  });
  process.env.VMPAL_API_KEY = "changed";
  await files.mkdir("test file");
  assert.deepEqual(await files.list("test file", {depth: 2}), [info]);
  assert.deepEqual(await files.stat("test file"), info);
  assert.equal((await files.grep("test file", "a+b & c")).items[0]?.line, 3);
  assert.deepEqual((await files.glob("test file", "*.ts")).files, ["x.ts"]);
  await files.move("test file", "/tmp/next");
  await files.remove("test file", {recursive:true});
});

test("bulk operations retain binary data, full paths, UTF-8 filenames and individual errors", async t => {
  const bytes = Buffer.concat([Buffer.from([0,255]),Buffer.from("\r\n--testBoundary-not-a-delimiter\r\n")]);
  const files = await setup(t, ({ route,url,data,contentType }, res) => {
    if (route === "POST /files/bulk-upload") {
      assert.equal(url.searchParams.get("atomic"), "true");
      assert.match(contentType!, /^multipart\/form-data; boundary=/);
      const form = data.toString();
      assert.match(form, /name="files\[0\]\.path"\r\n\r\n\/workspace\/a\/é\r\n/);
      assert.match(form, /name="files\[0\]\.file"; filename="upload"/);
      assert.match(form, /name="files\[1\]\.path"\r\n\r\n\/workspace\/b\/é\r\n/);
      assert(data.includes(bytes));
      return { files: [{path:"/workspace/a/é",bytes:bytes.length}],errors:["b failed"] };
    }
    if (route === "POST /files/bulk-download") {
      assert.deepEqual(JSON.parse(data.toString()), {paths:["/workspace/a/é","/workspace/b/é"]});
      res.writeHead(200,{"Content-Type":'multipart/form-data; boundary="testBoundary"'});
      for (const [kind,dir] of [["file","a"],["error","b"]] as const) {
        res.write("--testBoundary\r\nContent-Disposition: form-data; name=\"" + kind + "\"; filename=\"/workspace/" + dir +
          "/_\"; filename*=UTF-8''%2Fworkspace%2F" + dir + "%2F%C3%A9\r\nContent-Type: application/octet-stream\r\n\r\n");
        res.write(dir === "a" ? bytes : Buffer.from('{"path":"/workspace/b/é","message":"missing"}'));
        res.write("\r\n");
      }
      res.end("--testBoundary--\r\n");
    }
  });
  const result = await files.writeMany({"a/é":bytes,"b/é":"second file"});
  assert.deepEqual(result.errors,["b failed"]);
  const got = await files.readMany(["a/é","b/é"]);
  assert.deepEqual(got.files,{"/workspace/a/é":bytes});
  assert.deepEqual(got.errors,{"/workspace/b/é":"missing"});
});

test("watchDir streams events across chunks, including overflow, and closes on stop", async t => {
  const files = await setup(t, ({ route, url }, res) => {
    assert.equal(route, "GET /files/watch");
    assert.equal(url.searchParams.get("recursive"), "true");
    res.writeHead(200,{"Content-Type":"text/event-stream; charset=utf-8"});
    res.write("event: start\ndata: {}\n\n: ping\n\n");
    res.write("event: fs\r\ndata: {\"type\":\"create\",\"name\":\"dir/");
    res.write(Buffer.from([0xc3]));
    res.write(Buffer.from([0xa9]));
    res.write("\",\"isDir\":false,\"timestamp\":77}\r\n\r\nevent: overflow\ndata: {\"dropped\":true}\n\n");
  });
  const changes: FileEvent[] = [];
  let resolve!: () => void;
  const complete = new Promise<void>(done => { resolve = done; });
  const watch = await files.watchDir(".", event => {
    changes.push(event);
    if (event.type === "overflow") resolve();
  }, { recursive: true, signal: AbortSignal.timeout(3000) });
  await Promise.race([complete, watch.waitForExit()]);
  await watch.stop();
  await watch.waitForExit();
  assert.deepEqual(changes,[{type:"create",name:"dir/é",isDir:false,timestamp:77},{type:"overflow",dropped:true}]);
});

test("rejects unsafe paths, duplicate requests, missing parts, invalid events and VM clones", async t => {
  let count = 0;
  const files = await setup(t, ({route},res) => {
    count++;
    if (route === "POST /files/bulk-download") return res.writeHead(200,{"Content-Type":"multipart/form-data; boundary=x"}).end("--x--\r\n");
    if (route === "GET /files/watch") return res.writeHead(200,{"Content-Type":"text/event-stream"}).end("event: fs\ndata: {}\n\n");
    res.writeHead(403).end('{"message":"denied"}');
  });
  await assert.rejects(files.stat("../secret"), SandboxError);
  await assert.rejects(files.move("x","/"), SandboxError);
  await assert.rejects(files.list(".",{depth:0}), SandboxError);
  await assert.rejects(files.remove("//",{recursive:true}), SandboxError);
  await assert.rejects(files.readMany(["file","/workspace/file"]), SandboxError);
  await assert.rejects(files.writeMany({large:Buffer.alloc((16<<20)+1)}), SandboxError);
  const vm = await Sandbox.connect("vm_copy");
  await assert.rejects(vm.files.list("."), /Linux image/);
  assert.equal(count,0);
  await assert.rejects(files.readMany(["file"]), /batch/);
  const watch = await files.watchDir(".", () => {});
  await assert.rejects(watch.waitForExit(), /Invalid file event/);
  await assert.rejects(files.mkdir("test"), {message:"denied",status:403});
});
