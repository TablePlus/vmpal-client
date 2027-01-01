// As with Tests/driver.ts, run with Node.js 22.18+ to execute TypeScript directly.
import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate as tick } from "node:timers/promises";
import { type Sandbox, SandboxError, SandboxPool } from "../src/index.ts";

function gate() {
  let open!: () => void;
  const wait = new Promise<void>(resolve => { open = resolve; });
  return { wait, open };
}

function fake(id: string, deleted: string[], check = async () => "ready"): Sandbox {
  return {
    id,
    async info() { return { id, state: await check() }; },
    async delete() { deleted.push(id); },
  } as Sandbox;
}

test("prewarms within bounds and never returns or deletes acquired sandboxes", async () => {
  const deleted: string[] = [];
  let made = 0;
  const create = async () => fake(String(++made), deleted);
  for (const n of [0, 1.5, 9, NaN]) await assert.rejects(SandboxPool.create(create, n), RangeError);
  const pool = await SandboxPool.create(create, 2);
  assert.deepEqual(pool.stats(), { ready: 2, creating: 0, waiting: 0 });
  const boxes = await Promise.all(Array.from({ length: 12 }, () => pool.acquire()));
  assert.equal(new Set(boxes.map(b => b.id)).size, 12);
  await tick();
  assert.deepEqual(pool.stats(), { ready: 2, creating: 0, waiting: 0 });
  assert.equal(made, 14);
  await Promise.all([pool.close(), pool.close()]);
  assert.deepEqual(deleted.sort(), ["13", "14"]);
  await assert.rejects(pool.acquire(), /closed/);
  await Promise.all(boxes.map(b => b.delete()));
  assert.equal(new Set(deleted).size, 14);
});

test("partial warmup failure deletes every successful creation, including late arrivals", async () => {
  const deleted: string[] = [];
  let made = 0;
  await assert.rejects(SandboxPool.create(async () => {
    const n = ++made;
    if (n === 2) throw new Error("startup failed");
    await tick();
    return fake(String(n), deleted);
  }, 3), /startup failed/);
  assert.deepEqual(deleted.sort(), ["1", "3"]);
});

test("a failed background creation waits for new demand before retrying", async () => {
  let made = 0;
  const pool = await SandboxPool.create(async () => {
    if (++made === 2) throw new Error("capacity");
    return fake(String(made), []);
  });
  const one = await pool.acquire();
  await tick();
  assert.equal(made, 2);
  await assert.rejects(pool.acquire(), /capacity/);
  assert.equal(made, 2);
  const two = await pool.acquire();
  assert.equal(two.id, "3");
  await Promise.all([one.delete(), two.delete(), pool.close()]);
});

test("a repeated ID must never be delivered or deleted by the pool", async () => {
  const deleted: string[] = [];
  const pool = await SandboxPool.create(async () => fake("same", deleted));
  const caller = await pool.acquire();
  await assert.rejects(pool.acquire(), /unique ID/);
  await pool.close();
  assert.deepEqual(deleted, []);
  await caller.delete();
});

test("validates each checkout and replaces expired entries only once", async () => {
  const deleted: string[] = [];
  let made = 0;
  const pool = await SandboxPool.create(async () => {
    const id = String(++made);
    return fake(id, deleted, async () => {
      if (id === "1") throw new SandboxError("gone", 410);
      return id === "2" ? "deleted" : "ready";
    });
  });
  await assert.rejects(pool.acquire(), /not ready/);
  await tick();
  assert.equal(made, 2);
  assert.deepEqual(deleted, ["1", "2"]);
  const good = await pool.acquire();
  assert.equal(good.id, "3");
  await Promise.all([pool.close(), good.delete()]);
});

test("claims a fresh replacement after a 404 and keeps healthy entries on transport errors", async () => {
  let made = 0, checks = 0;
  const deleted: string[] = [];
  const pool = await SandboxPool.create(async () => fake(String(++made), deleted, async () => {
    if (++checks === 1) throw new SandboxError("unavailable", 503);
    if (checks === 2) throw new SandboxError("missing", 404);
    return "ready";
  }));
  await assert.rejects(pool.acquire(), /unavailable/);
  assert.equal(made, 1);
  const good = await pool.acquire();
  assert.equal(good.id, "2");
  assert.deepEqual(deleted, ["1"]);
  await Promise.all([pool.close(), good.delete()]);
});

test("a cancellation during a readiness check retains ownership and preserves queue order", async () => {
  const blocked = gate(), started = gate(), controller = new AbortController();
  let made = 0;
  const deleted: string[] = [];
  const pool = await SandboxPool.create(async () => fake(String(++made), deleted, async () => {
    started.open();
    await blocked.wait;
    return "ready";
  }));
  await assert.rejects(pool.acquire({ signal: AbortSignal.abort() }), { name: "AbortError" });
  const first = pool.acquire({ signal: controller.signal });
  await started.wait;
  const second = pool.acquire(), third = pool.acquire();
  controller.abort();
  await assert.rejects(first, { name: "AbortError" });
  assert.equal(pool.stats().waiting, 2);
  blocked.open();
  const boxes = await Promise.all([second, third]);
  assert.deepEqual(boxes.map(b => b.id), ["1", "2"]);
  await pool.close();
  assert.deepEqual(deleted, ["3"]);
  await Promise.all(boxes.map(b => b.delete()));
});

test("close rejects queued callers, waits for late refill and deletes only unused sandboxes", async () => {
  const deleted: string[] = [], blocked = gate(), started = gate();
  let made = 0;
  const pool = await SandboxPool.create(async () => {
    const n = ++made;
    if (n === 2) {
      started.open();
      await blocked.wait;
    }
    return fake(String(n), deleted);
  });
  const borrowed = await pool.acquire();
  await started.wait;
  const queue = Array.from({ length: 32 }, () => assert.rejects(pool.acquire(), /closed/));
  assert.deepEqual(pool.stats(), { ready: 0, creating: 1, waiting: 32 });
  await assert.rejects(pool.acquire(), { status: 429 });
  let closed = false;
  const done = pool.close().then(() => { closed = true; });
  await Promise.all(queue);
  assert.equal(closed, false);
  blocked.open();
  await done;
  assert.deepEqual(deleted, ["2"]);
  assert.deepEqual(pool.stats(), { ready: 0, creating: 0, waiting: 0 });
  await borrowed.delete();
});

test("close wins a race against verification and reports cleanup failure after trying every slot", async () => {
  const gate1 = gate(), started = gate(), deleted: string[] = [];
  let made = 0;
  const pool = await SandboxPool.create(async () => {
    const box = fake(String(++made), deleted, async () => {
      started.open();
      await gate1.wait;
      return "ready";
    });
    if (box.id === "2") box.delete = async () => { throw new Error("delete failed"); };
    return box;
  }, 2);
  const pending = assert.rejects(pool.acquire(), /closed/);
  await started.wait;
  const done = pool.close();
  await pending;
  gate1.open();
  await assert.rejects(done, AggregateError);
  assert.deepEqual(deleted, ["1"]);
});
