import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { test, type TestContext } from "node:test";
import type { Client } from "../src/client.ts";
import { Computer, SandboxError } from "../src/index.ts";

const key = "vmpal_sk_should_not_be_saved";
const video = Buffer.from("00000018667479706d70343200ff", "hex");
const png = Buffer.from("89504e470d0a1a0a", "hex");
const active = { id: "6690282d-ca8d-49aa-a0ea-b07855c419bb", state: "recording",
  startedAt: "2026-01-01T01:02:03Z", durationMs: 0, bytes: 0, fps: 6 };

async function fixture(t: TestContext) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "vmpal-failure-test-"));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const calls: string[] = [];
  const fail = new Set<string>();
  const client = {
    async call(method: string, route: string, { body }: {body?: Record<string, string>} = {}) {
      const action = method === "DELETE" ? "delete" : body?.action ?? route.split("/").at(-1)!;
      calls.push(action);
      if (fail.has(action)) throw new SandboxError(key);
      switch (action) {
        case "start": return active;
        case "stop": return { ...active, state: "ready", durationMs: 700, bytes: video.length, error: key };
        case "download": return video;
        case "screenshot": return png;
        case "tree": return { screen: { width: 720, height: 480 }, [key]: key, windows: [{ title: key, elements: [
          { role: "button", name: key, value: key, x: 2 }, { role: key, text: key }]}] };
        case "type": case "delete": return { ok: true };
        default: throw new Error("Unexpected operation");
      }
    },
  };
  return { root, calls, fail, ui: new Computer("vm_box", client as unknown as Client) };
}

test("successful tests return their value and discard without downloads", async t => {
  const { root, calls, ui } = await fixture(t);
  const value = await ui.recordOnFailure(root, async () => { await ui.type(key); return 42; });
  assert.equal(value, 42);
  assert.deepEqual(calls, ["start", "type", "stop", "delete"]);
  assert.deepEqual(await fs.readdir(root), []);
});

test("each failed test writes private artifacts and rethrows the same error", async t => {
  const { root, calls, ui } = await fixture(t);
  const problem = new Error(key);
  for (const includeTree of [false, true]) {
    await assert.rejects(ui.recordOnFailure(root, async () => { await ui.type(key); throw problem; },
      { includeTree, fps: 6, maxSeconds: 30, cursor: false }), error => error === problem);
  }
  assert.equal(calls.filter(c => c === "delete").length, 2);
  const folders = await fs.readdir(root);
  assert.equal(folders.length, 2);
  let trees = 0;
  for (const name of folders) {
    assert.match(name, /^vmpal-failure-/);
    const folder = path.join(root, name);
    assert.deepEqual(await fs.readFile(path.join(folder, "recording.mp4")), video);
    assert.deepEqual(await fs.readFile(path.join(folder, "screenshot.png")), png);
    if (process.platform !== "win32") assert.equal((await fs.stat(folder)).mode & 0o777, 0o700);
    for (const file of await fs.readdir(folder)) {
      const where = path.join(folder, file);
      if (process.platform !== "win32") assert.equal((await fs.stat(where)).mode & 0o777, 0o600);
      if (file.endsWith(".json")) assert(!((await fs.readFile(where, "utf8")).includes(key)));
      if (file === "tree.json") {
        trees++;
        assert.deepEqual(JSON.parse(await fs.readFile(where, "utf8")).windows[0].elements[0], { role: "button", x: 2 });
      }
    }
    const report = JSON.parse(await fs.readFile(path.join(folder, "diagnostics.json"), "utf8"));
    assert.equal(report.steps.at(-1).action, "type");
    assert.deepEqual(report.unavailable, []);
  }
  assert.equal(trees, 1);
});

test("cleanup failures and partial captures preserve the original synchronous error", async t => {
  const { root, calls, ui, fail } = await fixture(t);
  for (const action of ["stop", "delete", "tree"]) fail.add(action);
  const problem = new Error("test failed");
  await assert.rejects(ui.recordOnFailure(root, () => { throw problem; }), error => error === problem);
  assert.deepEqual(calls, ["start", "stop", "stop", "screenshot", "tree", "delete"]);
  const folder = path.join(root, (await fs.readdir(root))[0]!);
  assert.deepEqual(await fs.readFile(path.join(folder, "screenshot.png")), png);
  const report = JSON.parse(await fs.readFile(path.join(folder, "diagnostics.json"), "utf8"));
  assert.deepEqual(report.unavailable, ["tree", "recording"]);
});

test("invalid directory fails before starting and discard failures are visible on success", async t => {
  const { root, calls, ui, fail } = await fixture(t);
  await assert.rejects(ui.recordOnFailure("", () => assert.fail()), /directory/);
  await assert.rejects(ui.recordOnFailure(path.join(root, "missing"), () => assert.fail()), /directory/);
  assert.deepEqual(calls, []);
  fail.add("delete");
  await assert.rejects(ui.recordOnFailure(root, () => {}), /discard/);
});
