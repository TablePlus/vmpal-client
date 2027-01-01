import assert from "node:assert/strict";
import { once } from "node:events";
import http from "node:http";
import { test, type TestContext } from "node:test";
import { Client } from "../src/client.ts";
import { Processes, SandboxError } from "../src/index.ts";

async function service(t: TestContext, prefix: string, reply: (res: http.ServerResponse, attempt: number) => void) {
  const requests: URL[] = [];
  const server = http.createServer((req, res) => {
    const url = new URL(req.url!, "http://localhost");
    requests.push(url);
    assert.equal(req.method, "GET");
    assert.equal(req.headers.authorization, "Bearer test-key");
    assert.equal(url.pathname, prefix + "/toolbox/box/processes/p/logs");
    assert.equal(url.searchParams.get("follow"), "true");
    res.setHeader("Content-Type", "text/event-stream; charset=utf-8");
    reply(res, requests.length);
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.closeAllConnections(); server.close(); });
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  const saved = process.env;
  try {
    process.env = { VMPAL_V1_API_URL: "http://127.0.0.1:" + address.port + prefix, VMPAL_API_KEY: "test-key" };
    return { job: new Processes(new Client(), "/sandboxes/box", true).connect("p"), requests };
  } finally {
    process.env = saved;
  }
}

const frame = Buffer.from('event: log\r\nid: 6\r\ndata: {"channel":"stdout","cursor":"6",\r\ndata: "data":"你好","timestamp":1234}\r\n\r\n');
const state = 'event: state\nid: 7\ndata: {"cursor":"7","id":"p","kind":"exec","state":"terminal","exitCode":0}\n\n';
const eof = 'event: eof\nid: 7\ndata: {"cursor":"7"}\n\n';

for (const prefix of ["", "/v1/sandbox"]) {
  test("stream delivers live frames, resumes and skips replays at " + (prefix || "/"), {timeout: 5000}, async t => {
    let finish: () => void;
    const { job, requests } = await service(t, prefix, (res, attempt) => {
      if (attempt === 1) {
        res.write(': heartbeat\n\nevent: warning\nid: 5\ndata: {"cursor":"5","message":"expired"}\n\n');
        const split = frame.indexOf("你") + 1;
        res.write(frame.subarray(0, split));
        setImmediate(() => res.write(frame.subarray(split)));
        finish = () => res.end("event: log\nid: 7\ndata: {");
      } else if (attempt === 2) {
        res.write(frame);
        res.write('event: log\nid: 7\ndata: {"cursor":"7","channel":"stderr","data":"' +
          "a".repeat(87000) + '","timestamp":1250}\n\n');
        res.end(state);
      } else {
        res.end(state + eof);
      }
    });
    const events = [];
    for await (const event of job.streamLogs({ cursor: "2" })) {
      events.push(event);
      if (events.length === 2) finish!();
    }
    assert.deepEqual(requests.map(r => r.searchParams.get("cursor")), ["2", "6", "7"]);
    assert.deepEqual(events.map(e => e.type), ["warning", "log", "log", "state", "eof"]);
    assert.deepEqual(events[0], { type: "warning", cursor: "5", message: "expired" });
    assert.ok(events[1]?.type === "log" && events[1].frame.data === "你好");
    assert.ok(events[2]?.type === "log" && events[2].frame.data.length === 87000);
    assert.ok(events[3]?.type === "state" && events[3].state.exitCode === 0);
    assert.deepEqual(events[4], { type: "eof", cursor: "7" });
  });
}

test("breaking the loop closes the connection and reports discarded output", {timeout: 3000}, async t => {
  let closed!: () => void;
  const done = new Promise<void>(resolve => { closed = resolve; });
  const { job, requests } = await service(t, "", res => {
    res.on("close", closed);
    res.write(frame);
  });
  for await (const event of job.streamLogs()) {
    assert.equal(event.type, "warning");
    assert.equal(event.cursor, "5");
    break;
  }
  await done;
  assert.equal(requests.length, 1);
});

test("abort interrupts a blocked reader without reconnecting", {timeout: 3000}, async t => {
  const controller = new AbortController();
  const { job, requests } = await service(t, "", res => {
    res.write(": heartbeat\n\n");
    setImmediate(() => controller.abort());
  });
  await assert.rejects(job.streamLogs({ signal: controller.signal }).next(), { name: "AbortError" });
  assert.equal(requests.length, 1);
});

test("only transient failures are retried, at most twice", async t => {
  for (const [status, data, count] of [
    [403, "", 1], [503, "", 3], [200, ": heartbeat\n\n", 3],
    [200, 'event: error\ndata: {"message":"denied"}\n\n', 1],
    [200, "event: log\nid: 1\ndata: invalid\n\n", 1],
  ] as const) {
    const { job, requests } = await service(t, "", res => { res.writeHead(status).end(data); });
    await assert.rejects(job.streamLogs().next(), SandboxError);
    assert.equal(requests.length, count);
    await assert.rejects(job.streamLogs({cursor: "-1"}).next(), SandboxError);
    assert.equal(requests.length, count);
  }
});
