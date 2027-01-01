import assert from "node:assert/strict";
import { once } from "node:events";
import fs from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { test, type TestContext } from "node:test";
import { inspect } from "node:util";
import { Computer, Sandbox, SandboxError, type ClickOptions, type DesktopStep, type Result, type ScreenshotOptions } from "../src/index.ts";

const tree = {
  screen: { width: 1920, height: 1080 },
  prompt: { elements: [{ ref: "prompt", name: "Save", role: "button" }] },
  windows: [
    { id: "w1", app: "Editor", title: "File", flags: ["focused"], elements: [
      { ref: "field-1", name: "Save", role: "text field", states: ["editable", "focused"], x: 9, y: 5 },
      { ref: "field-2", text: "Save", role: "button" },
      { ref: "cancel", name: "Cancel", role: "button" },
      { name: "Save", role: "button" },
    ] },
    { id: "w2", app: "Terminal", title: "Shell" },
  ],
  shell: [{ ref: "shell", role: "button", name: "SAVE" }],
};
const variables = ["VMPAL_SANDBOX_SOCKET", "VMPAL_V1_API_URL", "VMPAL_API_KEY", "VMPAL_SANDBOX_URL",
  "VMPAL_SANDBOX_KEY", "DAYTONA_V2_API_URL", "DAYTONA_API_KEY"];
const saved = variables.map(k => [k, process.env[k]] as const);
function clear() { for (const k of variables) delete process.env[k]; }
test.beforeEach(clear);
test.afterEach(() => {
  clear();
  for (const [name, value] of saved) if (value !== undefined) process.env[name] = value;
});

async function host(t: TestContext, prefix = "", handle?: http.RequestListener) {
  clear();
  const calls: Record<string, string>[] = [];
  const replies: Record<string, unknown> = { tree, position: { x: 0, y: 12 } };
  const key = "fixture";
  const server = http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer " + key);
    if (req.method === "GET" && req.url === prefix + "/sandboxes/vm_box") {
      res.end(JSON.stringify({ id: "vm_box", state: "ready", class: "vm" }));
      return;
    }
    if (handle) return handle(req, res);
    assert.equal(req.method, "POST");
    assert.equal(req.url, prefix + "/sandboxes/vm_box/computer");
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString());
    calls.push(body);
    const reply = await replies[body.action];
    if (body.name === "Save") res.writeHead(409).end(JSON.stringify({ message: "Ambiguous name" }));
    else if (body.key === "Lost" || body.name === "Lost" || (body.count === 2 && body.x === 99)) res.destroy();
    else if (reply === "oversized") res.writeHead(200, { "Content-Length": (64 << 20) + 1 }).end();
    else if (Buffer.isBuffer(reply)) res.end(reply);
    else res.end(JSON.stringify(reply ?? { ok: body.ref !== "stale" }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.closeAllConnections(); server.close(); });
  const address = server.address();
  assert(address && typeof address === "object");
  const url = "http://127.0.0.1:" + address.port + prefix;
  if (prefix === "/v1") {
    const directory = await fs.mkdtemp(path.join(os.tmpdir(), "vmpal-ui-"));
    const socket = path.join(directory, "engine.sock");
    const engine = http.createServer((req, res) => {
      assert.equal(req.url, "/_vmpal/sandbox-api");
      res.end(JSON.stringify({ key, url, api: 1 }));
    });
    t.after(async () => {
      engine.close();
      await fs.rm(directory, { recursive: true, force: true });
    });
    engine.listen(socket);
    await once(engine, "listening");
    process.env.VMPAL_SANDBOX_SOCKET = socket;
  } else {
    process.env.VMPAL_V1_API_URL = url;
    process.env.VMPAL_API_KEY = key;
  }
  return { calls, replies };
}

test("native, Settings and Fleet keep MP4 recordings scoped to the VM", async t => {
  const id = "6690282d-ca8d-49aa-a0ea-b07855c419bb";
  const video = Buffer.from("\x00\x00\x00\x18ftypmp42\x00\xff", "latin1");
  const active = { id, state: "recording", startedAt: "2026-01-01T01:02:03Z", durationMs: 0, bytes: 0, fps: 4 };
  const ready = { ...active, state: "ready", durationMs: 700, bytes: video.length };
  for (const prefix of process.platform === "win32" ? ["", "/v1/sandbox"] : ["/v1", "", "/v1/sandbox"]) {
    const base = prefix + "/sandboxes/vm_box/recordings";
    let mode = "recording";
    let starts = 0, count = 0;
    await host(t, prefix, async (req, res) => {
      count++;
      const chunks: Buffer[] = [];
      for await (const part of req) chunks.push(part);
      const body = Buffer.concat(chunks).toString();
      switch (req.method + " " + req.url) {
        case "POST " + base + "/start":
          starts++;
          if (mode === "lost") { assert.equal(body, "{}"); res.destroy(); return; }
          assert.deepEqual(JSON.parse(body), { fps: 4, maxSeconds: 30, cursor: false });
          res.end(JSON.stringify(active)); return;
        case "GET " + base: res.end(JSON.stringify({ recordings: [active] })); return;
        case "GET " + base + "/" + id:
          res.end(JSON.stringify(mode === "badID" ? { ...active, id: "0" + id.slice(1) } : active)); return;
        case "POST " + base + "/" + id + "/stop":
          assert.equal(body, "{}"); mode = "ready"; res.end(JSON.stringify(ready)); return;
        case "GET " + base + "/" + id + "/download":
          if (mode === "recording") { res.writeHead(409).end('{"message":"still recording"}'); return; }
          res.setHeader("Content-Type", "video/mp4");
          if (mode === "oversized") res.setHeader("Content-Length", (32 << 20) + 1);
          res.end(mode === "invalid" ? "bogus" : video); return;
        case "DELETE " + base + "/" + id: res.end('{"ok":true}'); return;
        default: res.writeHead(404).end();
      }
    });
    const recordings = (await Sandbox.connect("vm_box")).computer.recordings;
    await assert.rejects(new Computer("linux").recordings.list(), /VM clone/);
    await assert.rejects(recordings.start({ fps: 1.5 }), /fps/);
    await assert.rejects(recordings.start({ maxSeconds: 601 }), /maxSeconds/);
    await assert.rejects(recordings.delete("../id"), /recording ID/);
    assert.equal(count, 0);
    assert.deepEqual(await recordings.start({ fps: 4, maxSeconds: 30, cursor: false }), active);
    assert.deepEqual(await recordings.list(), [active]);
    assert.deepEqual(await recordings.get(id), active);
    await assert.rejects(recordings.download(id), { status: 409 });
    assert.deepEqual(await recordings.stop(id), ready);
    assert.deepEqual(await recordings.stop(id), ready);
    assert.deepEqual(await recordings.download(id), video);
    mode = "badID"; await assert.rejects(recordings.get(id), /response/);
    mode = "invalid"; await assert.rejects(recordings.download(id), /MP4/);
    mode = "oversized"; await assert.rejects(recordings.download(id), /32 MiB/);
    await recordings.delete(id);
    mode = "lost"; await assert.rejects(recordings.start(), SandboxError);
    assert.equal(starts, 2);
  }
});

test("native, Settings and Fleet keep refs and input scoped to one Computer", async t => {
  const sessions = new Set();
  for (const prefix of process.platform === "win32" ? ["", "/v1/sandbox"] : ["/v1", "", "/v1/sandbox"]) {
    const { calls, replies } = await host(t, prefix);
    const ui = (await Sandbox.connect("vm_box")).computer;
    const other = (await Sandbox.connect("vm_box")).computer;
    process.env.VMPAL_API_KEY = "changed";
    assert.deepEqual(await ui.display(), tree.screen);
    assert.deepEqual(await ui.windows(), tree.windows);
    assert.deepEqual(await ui.position(), replies.position);
    const [field] = await ui.find({ name: "sAVe", role: "Text Field" });
    assert(field);
    await ui.focus(field.ref);
    await ui.setValue(field.ref, "");
    await ui.clickElement("cancel");
    await ui.clickText("Cancel");
    await ui.drag(0, 1, 2, 3);
    await ui.drag(3, 4, 5, 6, 50);
    await ui.holdKey("Enter", 30000);
    await ui.keyDown("Shift");
    await ui.mouseDown();
    await ui.move(20, 40);
    await ui.mouseUp();
    await ui.keyUp("Shift");
    await ui.releaseInput();
    await other.releaseInput();
    const second = calls.pop()!.session!;
    const first = calls[0]!.session!;
    for (const session of [first, second]) {
      assert.match(session, /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
      assert(!sessions.has(session));
      sessions.add(session);
    }
    assert(calls.every(c => c.session === first));
    assert.deepEqual(calls.map(({ session, ...fields }) => fields), [
      { action: "tree" }, { action: "tree" }, { action: "position" }, { action: "tree" },
      { action: "focus", ref: "field-1" }, { action: "setValue", ref: "field-1", value: "" },
      { action: "clickElement", ref: "cancel" }, { action: "clickElement", name: "Cancel" },
      { action: "drag", fromX: 0, fromY: 1, toX: 2, toY: 3, durationMs: 500 },
      { action: "drag", fromX: 3, fromY: 4, toX: 5, toY: 6, durationMs: 50 },
      { action: "holdKey", key: "Enter", durationMs: 30000 },
      { action: "keyDown", key: "Shift" }, { action: "mouseDown" }, { action: "move", x: 20, y: 40 },
      { action: "mouseUp" }, { action: "keyUp", key: "Shift" }, { action: "releaseInput" },
    ]);
  }
});

test("clicks and raw PNG/JPEG use the same desktop session over local and Fleet", async t => {
  for (const prefix of process.platform === "win32" ? ["", "/v1/sandbox"] : ["/v1", "", "/v1/sandbox"]) {
    const { calls, replies } = await host(t, prefix);
    const ui = (await Sandbox.connect("vm_box")).computer;
    process.env.VMPAL_API_KEY = "changed";
    replies.screenshot = Buffer.from("89504e470d0a1a0a", "hex");
    assert.deepEqual(await ui.screenshot(), replies.screenshot);
    replies.screenshot = Buffer.from("ffd8ff00", "hex");
    const crop: ScreenshotOptions = { region: [0, 10, 800, 600], maxWidth: 400, format: "jpeg", quality: 80, cursor: true };
    assert.deepEqual(await ui.screenshot(crop), replies.screenshot);
    await ui.click(0, 1);
    await ui.rightClick(1, 2, { modifiers: ["ctrl"] });
    await ui.middleClick(2, 3);
    await ui.doubleClick(3, 4, { modifiers: ["cmd"] });
    const triple: ClickOptions = { button: "left", count: 3, modifiers: ["shift", "alt"] };
    await ui.click(65535, 0, triple);
    assert(calls[0]?.session);
    assert(calls.every(c => c.session === calls[0]?.session));
    assert.deepEqual(calls.map(({ session, ...body }) => body), [
      { action: "screenshot" }, { action: "screenshot", ...crop },
      { action: "click", x: 0, y: 1 },
      { action: "click", x: 1, y: 2, button: "right", modifiers: ["ctrl"] },
      { action: "click", x: 2, y: 3, button: "middle" },
      { action: "click", x: 3, y: 4, count: 2, modifiers: ["cmd"] },
      { action: "click", x: 65535, y: 0, ...triple },
    ]);
  }
});

test("validate click and screenshot options before sending desktop requests", async t => {
  const { calls } = await host(t);
  const ui = new Computer("vm_box");
  for (const options of [
    null, "jpeg", [], { action: "click" }, { region: [] }, { region: "1234" }, { region: [0, 0, 5] },
    { region: [-1, 0, 1, 1] }, { region: [0, 0, 65536, 1] }, { region: [0, 0, 1, 0] }, { region: [5, 0, 1, 1] },
    { region: [false, 0, 1, 1] }, { region: [1.5, 0, 2, 1] }, { maxWidth: 0 }, { maxWidth: 8193 },
    { format: "jpg" }, { quality: 80 }, { format: "png", quality: 80 },
    { format: "jpeg", quality: 0 }, { format: "jpeg", quality: 101 }, { cursor: 1 },
  ]) await assert.rejects(ui.screenshot(options as ScreenshotOptions), SandboxError);
  for (const options of [
    null, "right", { session: "other" }, { button: "other" }, { count: false }, { count: 0 }, { count: 4 }, { count: 1.5 },
    { button: "right", count: 2 }, { button: "middle", count: 3 }, { modifiers: new Array(1) },
    { modifiers: ["shift", "shift"] }, { modifiers: "cmd" }, { modifiers: ["super"] },
  ]) await assert.rejects(ui.click(1, 2, options as ClickOptions), SandboxError);
  await assert.rejects(ui.doubleClick(-1, 0), SandboxError);
  await assert.rejects(ui.middleClick(0, 65536), SandboxError);
  assert.equal(calls.length, 0);
});

test("never repeat a click or accept a screenshot in the wrong format", async t => {
  const { calls, replies } = await host(t, "/v1/sandbox");
  const ui = new Computer("vm_box");
  await assert.rejects(ui.doubleClick(99, 0), SandboxError);
  replies.screenshot = Buffer.from("89504e470d0a1a0a", "hex");
  await assert.rejects(ui.screenshot({ format: "jpeg" }), /JPEG/);
  replies.screenshot = Buffer.from("ffd8ff", "hex");
  await assert.rejects(ui.screenshot(), /PNG/);
  assert.deepEqual(calls.map(c => c.action), ["click", "screenshot", "screenshot"]);
  assert.deepEqual((await ui.captureFailure()).steps.map(s => s.ok), [false, false, false]);
});

test("reject oversized screenshots before reading the body", async t => {
  const { replies } = await host(t);
  replies.screenshot = "oversized";
  await assert.rejects(new Computer("vm_box").screenshot(), /64 MiB/);
});

test("find queries one fresh tree and returns only referenced elements", async t => {
  const { calls, replies } = await host(t);
  const ui = new Computer("vm_box");
  assert.deepEqual((await ui.find({ name: "Save", role: "BUTTON" })).map(e => e.ref), ["prompt", "shell"]);
  assert.deepEqual((await ui.find({ name: "save" })).map(e => e.ref), ["prompt", "field-1", "shell"]);
  assert.equal((await ui.find({ role: "button" })).length, 4);
  assert.equal((await ui.find()).length, 5);
  assert.deepEqual(await ui.find({ name: "sav" }), []);
  replies.tree = { windows: [], screen: tree.screen };
  assert.deepEqual(await ui.find(), []);
  assert.equal(calls.length, 6);
});

test("find combines case-insensitive name, substring, role and state with an exact window ID", async t => {
  const { calls } = await host(t);
  const ui = new Computer("vm_box");
  const refs = async (options: Parameters<Computer["find"]>[0]) => (await ui.find(options)).map(e => e.ref);
  assert.deepEqual(await refs({ contains: "AV" }), ["prompt", "field-1", "shell"]);
  assert.deepEqual(await refs({ contains: "AV", windowId: "w1" }), ["field-1"]);
  assert.deepEqual(await refs({ name: "save", role: "Text Field", state: "FOCUSED", contains: "av" }), ["field-1"]);
  assert.deepEqual(await refs({ windowId: "W1" }), []);
  assert.deepEqual(await refs({ windowId: "w2" }), []);
  assert.deepEqual(await refs({ name: "save", state: "focus" }), []);
  assert.deepEqual(await refs({ name: "save", contains: "can" }), []);
  assert.deepEqual(calls.map(c => c.action), Array(7).fill("tree"));
});

test("new desktop operations use one host request and the same session over local and Fleet", async t => {
  for (const prefix of process.platform === "win32" ? ["", "/v1/sandbox"] : ["/v1", "", "/v1/sandbox"]) {
    const { calls, replies } = await host(t, prefix);
    const pc = (await Sandbox.connect("vm_box")).computer;
    const element = { role: "button", ref: "ref1", name: "Continue", x: 1, y: 2, width: 3, height: 4 };
    replies.waitForElement = { ok: true, element };
    process.env.VMPAL_API_KEY = "new key";
    assert.deepEqual(await pc.waitForElement("Continue"), element);
    await pc.fill("Email", "test@example.com", { role: "text field" });
    await pc.fill("Email", "", { timeoutMs: 1 });
    await pc.smartClick("Continue", { role: "button", timeoutMs: 30000 });
    await pc.waitForText("Loading", { gone: true, timeoutMs: 500 });
    await pc.waitForText("Dashboard");
    await pc.waitForIdle({ timeoutMs: 999 });
    await pc.waitForIdle();
    assert(calls[0]?.session);
    assert(calls.every(c => c.session === calls[0]?.session));
    assert.deepEqual(calls.map(({ session, ...body }) => body), [
      { action: "waitForElement", name: "Continue", timeoutMs: 10000 },
      { action: "fill", name: "Email", role: "text field", value: "test@example.com", timeoutMs: 10000 },
      { action: "fill", name: "Email", value: "", timeoutMs: 1 },
      { action: "smartClick", name: "Continue", role: "button", timeoutMs: 30000 },
      { action: "waitForText", text: "Loading", gone: true, timeoutMs: 500 },
      { action: "waitForText", text: "Dashboard", timeoutMs: 10000 },
      { action: "waitForIdle", timeoutMs: 999 },
      { action: "waitForIdle", timeoutMs: 10000 },
    ]);
  }
});

test("wait and edit fail closed on lost replies, ambiguity and malformed results", async t => {
  const { calls, replies } = await host(t, "/v1/sandbox");
  const ui = new Computer("vm_box");
  await assert.rejects(ui.smartClick("Save"), /Ambiguous/);
  await assert.rejects(ui.smartClick("Lost"), SandboxError);
  await assert.rejects(ui.fill("Lost", "once"), SandboxError);
  replies.fill = { ok: false };
  await assert.rejects(ui.fill("Field", "once"), SandboxError);
  assert.deepEqual(calls.map(c => c.action), ["smartClick", "smartClick", "fill", "fill"]);
  for (const element of [undefined, null, {}, { ref: 1, role: "button" }, { ref: " ", role: "button" },
    { ref: "a" }, { ref: "a", role: " " }]) {
    replies.waitForElement = { ok: true, element };
    await assert.rejects(ui.waitForElement("Field"), /invalid element/);
  }
  replies.waitForElement = { element: { ref: "a", role: "button" } };
  await assert.rejects(ui.waitForElement("Field"), SandboxError);
  replies.waitForText = { ok: 1 };
  replies.waitForIdle = { ok: false };
  await assert.rejects(ui.waitForText("Saving"), SandboxError);
  await assert.rejects(ui.waitForIdle(), SandboxError);
});

test("smart inputs reject bad filters, long names, unverifiable values and invalid timeouts before sending", async t => {
  const { calls } = await host(t);
  const pc = new Computer("vm_box");
  for (const timeoutMs of [0, -1, 30001, 1.5, NaN, true as any]) {
    await assert.rejects(pc.waitForElement("Edit", { timeoutMs }), SandboxError);
    await assert.rejects(pc.waitForIdle({ timeoutMs }), SandboxError);
    await assert.rejects(pc.waitForText("Text", { timeoutMs }), SandboxError);
    await assert.rejects(pc.fill("Field", "", { timeoutMs }), SandboxError);
    await assert.rejects(pc.smartClick("Go", { timeoutMs }), SandboxError);
  }
  for (const options of [{ windowId: "" }, { state: "  " }, { contains: null as any }]) {
    await assert.rejects(pc.find(options), SandboxError);
  }
  await assert.rejects(pc.waitForElement(" "), SandboxError);
  await assert.rejects(pc.waitForElement("\ud800"), SandboxError);
  await assert.rejects(pc.smartClick("Go", { role: " " }), SandboxError);
  await assert.rejects(pc.smartClick("é".repeat(2049)), SandboxError);
  await assert.rejects(pc.fill("Name", "test", { role: "x".repeat(4097) }), SandboxError);
  for (const value of [null, "\r", "a\nb", "\t", "\u2029", "a\0b", "\x7f", "\ud800", "\u200c"]) {
    await assert.rejects(pc.fill("Name", value as any), SandboxError);
  }
  await assert.rejects(pc.fill("Name", "𐐀".repeat(80)), /setValue/);
  await assert.rejects(pc.waitForText(" "), SandboxError);
  await assert.rejects(pc.waitForText("\udc00"), SandboxError);
  await assert.rejects(pc.waitForText("Text", { gone: 1 as any }), SandboxError);
  await assert.rejects(pc.waitForText("𐐀".repeat(201)), SandboxError);
  assert.deepEqual(calls, []);
  await pc.waitForText("𐐀".repeat(200), { gone: false });
  assert.equal("gone" in calls[0]!, false);
  await pc.fill("é".repeat(2048), "𐐀".repeat(79) + "a");
  assert.equal(calls.length, 2);
});

test("captureFailure keeps sensitive artifacts in memory and out of logs and JSON", async t => {
  const { calls, replies } = await host(t, "/v1/sandbox");
  const pc = new Computer("vm_box");
  replies.screenshot = Buffer.concat([Buffer.from("89504e470d0a1a0a", "hex"), Buffer.from("PRIVATE_SCREEN")]);
  replies.tree = { ...tree, prompt: { title: "PRIVATE_PROMPT" } };
  const result: Result = { ok: false, exitCode: 2, state: "failed", reason: "PRIVATE_ERROR", stdout: "PRIVATE_OUT",
    stderr: "PRIVATE_ERR", truncated: false, seconds: 0.1 };
  const report = await pc.captureFailure(result);
  assert.deepEqual(calls.map(c => c.action), ["screenshot", "tree"]);
  assert.equal(calls[0]?.session, calls[1]?.session);
  assert.equal(new Date(report.capturedAt).toISOString(), report.capturedAt);
  assert.deepEqual(report.screenshot, replies.screenshot);
  assert.deepEqual(report.tree, replies.tree);
  assert.equal(report.result, result);
  assert.deepEqual(report.unavailable, []);
  assert.deepEqual(JSON.parse(JSON.stringify(report)), { capturedAt: report.capturedAt, unavailable: [], steps: [] });
  assert.doesNotMatch(inspect(report, { depth: null }), /PRIVATE_|Buffer|stdout|prompt/);
  assert.deepEqual({ ...report }, { capturedAt: report.capturedAt, unavailable: [], steps: [] });
});

test("diagnostics record only completed action names, timings and acknowledgement outcomes", async t => {
  const { calls, replies } = await host(t, "/v1/sandbox");
  const pc = new Computer("vm_box");
  await pc.fill("PRIVATE_NAME", "PRIVATE_VALUE", { role: "PRIVATE_ROLE" });
  await pc.type("PRIVATE_TEXT");
  await pc.click(111, 222);
  await pc.clickElement("PRIVATE_REF");
  await pc.waitForText("PRIVATE_LABEL");
  await assert.rejects(pc.smartClick("Save"), /Ambiguous/);
  await assert.rejects(pc.press("Lost"), SandboxError);
  await assert.rejects(pc.focus("stale"), SandboxError);
  replies.waitForElement = { ok: true, element: { role: "button" } };
  replies.position = { x: 12, y: -1 };
  replies.tree = { screen: { height: 20 } };
  await assert.rejects(pc.waitForElement("PRIVATE_NAME"), SandboxError);
  await assert.rejects(pc.position(), SandboxError);
  await assert.rejects(pc.display(), SandboxError);
  await assert.rejects(pc.screenshot(), SandboxError);
  await assert.rejects(pc.fill("", "bad"), SandboxError); // rejected locally
  const report = await pc.captureFailure();
  const steps: DesktopStep[] = report.steps;
  assert.deepEqual(steps.map(({action, ok}) => [action, ok]), [
    ["fill", true], ["type", true], ["click", true], ["clickElement", true], ["waitForText", true],
    ["smartClick", false], ["press", false], ["focus", false], ["waitForElement", false],
    ["position", false], ["tree", false], ["screenshot", false],
  ]);
  assert.equal(calls.length, steps.length + 2);
  for (const step of steps) {
    assert.deepEqual(Object.keys(step).sort(), ["action", "elapsedMs", "ok"]);
    assert(Number.isInteger(step.elapsedMs) && step.elapsedMs >= 0);
  }
  for (const text of [JSON.stringify(report), inspect(report, { depth: null })]) {
    assert(!text.includes(calls[0]!.session!));
    assert.doesNotMatch(text, /PRIVATE_|Ambiguous|Lost|stale|vm_box/);
  }
});

test("history keeps the last 32 user calls on one handle and reports independent snapshots", async t => {
  const { calls } = await host(t);
  const pc = new Computer("vm_box");
  const other = new Computer("vm_box");
  await pc.type("discard");
  await pc.waitForText("discard");
  await pc.clickText("Start");
  for (let i = 0; i < 30; ++i) await pc.position();
  await pc.waitForIdle();
  await other.press("Enter");
  const first = await pc.captureFailure();
  const second = await pc.captureFailure();
  assert.deepEqual(first.steps.map(s => s.action), ["clickElement", ...Array(30).fill("position"), "waitForIdle"]);
  assert.deepEqual(first.steps, second.steps);
  first.steps[0]!.action = "focus";
  first.steps.pop();
  assert.equal(second.steps.length, 32);
  assert.equal(second.steps[0]!.action, "clickElement");
  assert.deepEqual((await pc.captureFailure()).steps, second.steps);
  assert.deepEqual((await other.captureFailure()).steps.map(s => s.action), ["press"]);
  assert.equal(calls.length, 35 + 4 * 2);
});

test("a concurrent user request appears in the next report while diagnostic reads never do", async t => {
  const { calls, replies } = await host(t);
  const pc = new Computer("vm_box");
  let release!: (image: Buffer) => void;
  replies.screenshot = new Promise<Buffer>(resolve => { release = resolve; });
  const pending = pc.captureFailure();
  await pc.waitForIdle();
  release(Buffer.from("89504e470d0a1a0a", "hex"));
  assert.deepEqual((await pending).steps, []);
  assert.deepEqual((await pc.captureFailure()).steps.map(s => s.action), ["waitForIdle"]);
  assert.equal(calls.length, 5);
});

test("captureFailure attempts each artifact once and keeps whichever succeeds", async t => {
  const { calls, replies } = await host(t);
  const pc = new Computer("vm_box");
  const noScreenshot = await pc.captureFailure();
  assert.deepEqual(noScreenshot.unavailable, ["screenshot"]);
  assert.equal(noScreenshot.screenshot, undefined);
  assert.equal(noScreenshot.result, undefined);
  assert.deepEqual(noScreenshot.tree, tree);
  replies.screenshot = Buffer.from("89504e470d0a1a0a", "hex");
  replies.tree = "PRIVATE_ERROR";
  const noTree = await pc.captureFailure();
  assert.deepEqual(noTree.unavailable, ["tree"]);
  assert.equal(noTree.tree, undefined);
  assert.deepEqual(noTree.screenshot, replies.screenshot);
  assert.doesNotMatch(inspect(noTree), /PRIVATE_/);
  replies.screenshot = Buffer.from("bad");
  assert.deepEqual((await pc.captureFailure()).unavailable, ["screenshot", "tree"]);
  assert.deepEqual(calls.map(c => c.action), ["screenshot", "tree", "screenshot", "tree", "screenshot", "tree"]);
});

test("errors never replay input or guess an element", async t => {
  const { calls, replies } = await host(t);
  const ui = new Computer("vm_box");
  await assert.rejects(ui.clickText("Save"), /Ambiguous/);
  await assert.rejects(ui.focus("stale"), /could not apply/);
  await assert.rejects(ui.keyDown("Lost"), SandboxError);
  assert.deepEqual(calls.map(c => c.action), ["clickElement", "focus", "keyDown"]);
  replies.position = { x: true, y: 5 };
  replies.tree = { screen: { width: 1 }, windows: {} };
  await assert.rejects(ui.position(), SandboxError);
  await assert.rejects(ui.display(), SandboxError);
  await assert.rejects(ui.windows(), SandboxError);
  replies.tree = { windows: [], shell: {} };
  await assert.rejects(ui.find(), /element list/);
});

test("invalid input rejected before sending", async t => {
  const { calls } = await host(t);
  const ui = new Computer("vm_box");
  await assert.rejects(new Computer("linux").mouseDown(), /VM clone/);
  for (const ms of [49, 5001, 500.5, NaN]) await assert.rejects(ui.drag(1, 2, 3, 4, ms), SandboxError);
  await assert.rejects(ui.drag(0, 1, -1, 2), SandboxError);
  for (const ms of [0, 30001, 1.5, Infinity]) await assert.rejects(ui.holdKey("a", ms), SandboxError);
  await assert.rejects(ui.clickText(" "), SandboxError);
  await assert.rejects(ui.focus(""), SandboxError);
  await assert.rejects(ui.keyUp(""), SandboxError);
  await assert.rejects(ui.setValue("id", null as any), SandboxError);
  assert.deepEqual(calls, []);
});
