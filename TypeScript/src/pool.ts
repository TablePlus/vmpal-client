import { SandboxError } from "./client.ts";
import type { Sandbox } from "./sandbox.ts";

interface Slot {
  box?: Sandbox;
  task?: Promise<void>;
}

interface Waiter {
  assigned: boolean;
  resolve: (box: Sandbox) => void;
  reject: (error: unknown) => void;
}

/** Keeps fresh sandboxes ready. An acquired sandbox belongs to the caller and never returns to the pool. */
export class SandboxPool {
  readonly #factory: () => Promise<Sandbox>;
  readonly #slots: Slot[];
  readonly #waiting = new Set<Waiter>();
  readonly #seen = new Set<string>();
  #refillError?: { reason: unknown };
  #closing?: Promise<void>;

  private constructor(factory: () => Promise<Sandbox>, size: number) {
    this.#factory = factory;
    this.#slots = Array.from({ length: size }, () => ({}));
  }

  /** Warm one to eight sandboxes. The factory must create a new sandbox on every call. */
  static async create(factory: () => Promise<Sandbox>, size = 1): Promise<SandboxPool> {
    if (typeof factory !== "function") throw new TypeError("Specify a sandbox factory.");
    if (!Number.isInteger(size) || size < 1 || size > 8) throw new RangeError("Pool size must be an integer from 1 to 8.");
    const pool = new SandboxPool(factory, size);
    const results = await Promise.allSettled(pool.#slots.map(async slot => {
      slot.box = await pool.#make();
    }));
    const failed = results.find(result => result.status === "rejected");
    if (failed) {
      try {
        await pool.close();
      } catch (cleanup) {
        throw new AggregateError([failed.reason, cleanup], "Sandbox pool setup and cleanup failed.");
      }
      throw failed.reason;
    }
    return pool;
  }

  async #make(): Promise<Sandbox> {
    const box = await this.#factory();
    if (!box?.id || typeof box.info !== "function" || typeof box.delete !== "function" || this.#seen.has(box.id)) {
      // A duplicate may already belong to a caller. Never delete it or hand it out again.
      throw new SandboxError("The factory must return a new sandbox with a unique ID.");
    }
    this.#seen.add(box.id);
    return box;
  }

  stats(): { ready: number; creating: number; waiting: number } {
    const ready = this.#slots.filter(slot => slot.box && !slot.task).length;
    const creating = this.#slots.filter(slot => slot.task && !slot.box).length;
    return { ready, creating, waiting: this.#waiting.size };
  }

  /** Acquire one fresh sandbox. Delete it when finished. Up to 32 calls can wait at once. */
  async acquire({ signal }: { signal?: AbortSignal } = {}): Promise<Sandbox> {
    signal?.throwIfAborted();
    if (this.#closing) throw new SandboxError("The sandbox pool is closed.");
    if (this.#waiting.size >= 32) throw new SandboxError("The sandbox pool queue is full.", 429);
    let cancel: () => void;
    const result = new Promise<Sandbox>((resolve, reject) => {
      const waiter = { assigned: false, resolve, reject };
      cancel = () => {
        if (this.#waiting.delete(waiter)) reject(signal?.reason);
      };
      signal?.addEventListener("abort", cancel, { once: true });
      this.#waiting.add(waiter);
      this.#dispatch();
    });
    try {
      return await result;
    } finally {
      signal?.removeEventListener("abort", cancel!);
    }
  }

  #dispatch(): void {
    if (this.#closing) return;
    for (const waiter of this.#waiting) {
      if (waiter.assigned) continue;
      const ready = this.#slots.find(s => !s.task && s.box);
      if (!ready && this.#refillError) {
        this.#waiting.delete(waiter);
        waiter.reject(this.#refillError.reason);
        this.#refillError = undefined;
        continue;
      }
      const slot = ready ?? this.#slots.find(s => !s.task);
      if (!slot) return;
      waiter.assigned = true;
      slot.task = Promise.resolve().then(() => this.#serve(slot, waiter));
    }
  }

  async #ready(box: Sandbox): Promise<boolean> {
    try {
      const info = await box.info();
      return info.id === box.id && info.state === "ready";
    } catch (error) {
      if (error instanceof SandboxError && (error.status === 404 || error.status === 410)) return false;
      throw error;
    }
  }

  async #serve(slot: Slot, waiter?: Waiter): Promise<void> {
    let delivered = false;
    try {
      if (this.#closing) return;
      slot.box ??= await this.#make();
      if (!waiter) return;
      // A warm sandbox can expire before it is requested. Replace a stale entry just once.
      for (let attempt = 0; this.#waiting.has(waiter); attempt++) {
        if (await this.#ready(slot.box)) {
          if (this.#waiting.delete(waiter)) {
            waiter.resolve(slot.box);
            slot.box = undefined;
            delivered = true;
          }
          return;
        }
        await slot.box.delete();
        slot.box = undefined;
        if (attempt > 0) throw new SandboxError("The replacement sandbox was not ready.");
        if (!this.#waiting.has(waiter)) return;
        slot.box = await this.#make();
      }
    } catch (error) {
      // A failed background refill leaves this slot empty until there is demand.
      if (!waiter) this.#refillError ??= { reason: error };
      else if (this.#waiting.delete(waiter)) waiter.reject(error);
    } finally {
      slot.task = undefined;
      if (delivered && !this.#closing) slot.task = Promise.resolve().then(() => this.#serve(slot));
      this.#dispatch();
    }
  }

  /** Reject pending acquisitions and delete unused sandboxes, including those still starting. */
  close(): Promise<void> {
    if (!this.#closing) {
      this.#closing = Promise.resolve().then(async () => {
        const results = await Promise.allSettled(this.#slots.map(async slot => {
          await slot.task;
          const box = slot.box;
          slot.box = undefined;
          await box?.delete();
        }));
        this.#seen.clear();
        const errors = results.flatMap(result => result.status === "rejected" ? [result.reason] : []);
        if (errors.length) throw new AggregateError(errors, "Could not delete every unused sandbox.");
      });
      for (const waiter of this.#waiting) waiter.reject(new SandboxError("The sandbox pool is closed."));
      this.#waiting.clear();
    }
    return this.#closing;
  }

  async [Symbol.asyncDispose](): Promise<void> {
    await this.close();
  }
}
