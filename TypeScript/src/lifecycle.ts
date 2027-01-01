import { setTimeout as delay } from "node:timers/promises";
import { type Client, SandboxError } from "./client.ts";
import { get } from "./fleet.ts";
import type { CreateOptions, SandboxInfo } from "./sandbox.ts";

export interface LifecycleOptions {
  /** Seconds to wait for the requested state. Defaults to ten minutes. */
  timeout?: number;
  /** Stops waiting. An accepted transition on an existing disk is not undone. */
  signal?: AbortSignal;
}

export interface LifecyclePolicy {
  /** Idle expiry in seconds. Defaults to 1800 at creation. -1 disables idle expiry. */
  idleSeconds?: number;
  /** Running time in seconds. Defaults to 43200 at creation. */
  lifetimeSeconds?: number;
  onTimeout?: "stop" | "pause" | "delete";
  onIdleTimeout?: "stop" | "pause" | "delete";
  wakeOnRequest?: boolean;
}

export interface VolumeMount {
  /** Existing disk ID or name. */
  volume: string;
  /** /mnt/<name>, excluding /mnt/scratch. */
  mountPath: string;
}

interface StorageItem {
  id: string;
  name: string;
  status: string;
  createdAt: string;
  updatedAt: string;
}

export interface Image extends StorageItem {
  diskMiB: number;
}

export interface Volume extends StorageItem {
  type: "disk";
  sizeGiB: number;
}

const storageKey = "Use a Settings key for volumes or a Settings or Fleet key for disk images.";

export function resource(value: string): string {
  if (typeof value !== "string" || !/^[A-Za-z0-9_.-]{1,64}$/.test(value) || [".", "..", "search"].includes(value)) {
    throw new SandboxError("Invalid image or volume ID or name.");
  }
  return value;
}

export function checkCreate(client: Client, options: CreateOptions): void {
  if (options.idempotencyKey !== undefined) {
    if (!client.keyed) throw new SandboxError("idempotencyKey for image creation requires a Settings or Fleet key.");
    if (typeof options.idempotencyKey !== "string" || !/^[!-~]{1,512}$/.test(options.idempotencyKey)) {
      throw new SandboxError("Use 1 to 512 visible ASCII characters without spaces for idempotencyKey.");
    }
  }
  const { persistent, wakeOnRequest, onTimeout, onIdleTimeout, volumes, env, labels, user } = options;
  if (!client.keyed && [persistent, wakeOnRequest, onTimeout, onIdleTimeout, volumes, env, labels, user].some(v => v !== undefined)) {
    throw new SandboxError("For persistence, volumes, lifecycle settings, env, labels or user, set VMPAL_V1_API_URL and VMPAL_API_KEY.");
  }
  if (wakeOnRequest && !persistent) throw new SandboxError("wakeOnRequest requires persistent: true.");
  for (const action of [onTimeout, onIdleTimeout]) {
    if (action === undefined || action === "delete") continue;
    if (action !== "stop" && action !== "pause") throw new SandboxError("Expiry action must be stop, pause or delete.");
    if (!persistent) throw new SandboxError("stop and pause require persistent: true.");
    if (action === "pause" && volumes?.length) throw new SandboxError("A sandbox with a volume cannot pause.");
  }
  if (volumes === undefined) return;
  if (!Array.isArray(volumes) || volumes.length > 1) throw new SandboxError("A sandbox can mount one disk volume.");
  for (const mount of volumes) {
    resource(mount?.volume);
    if (Object.keys(mount).some(k => !["volume", "mountPath"].includes(k)) ||
        typeof mount.mountPath !== "string" || !/^\/mnt\/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(mount.mountPath) ||
        mount.mountPath === "/mnt/scratch") {
      throw new SandboxError("Use a writable volume and mountPath /mnt/<name> other than /mnt/scratch.");
    }
  }
}

export function policy(options: LifecyclePolicy) {
  return {
    timeout_seconds: options.lifetimeSeconds, idle_expiry_seconds: options.idleSeconds,
    wake_on_request: options.wakeOnRequest, on_timeout: options.onTimeout, on_idle_timeout: options.onIdleTimeout,
  };
}

export function deadline({ timeout = 600, signal }: LifecycleOptions): number {
  signal?.throwIfAborted();
  if (!Number.isFinite(timeout) || timeout <= 0) throw new SandboxError("timeout must be positive.");
  return Date.now() + timeout * 1000;
}

type Action = "stop" | "start" | "restart" | "pause" | "resume";

export async function transition(client: Client, path: string, id: string, action: Action, options: LifecycleOptions): Promise<void> {
  const until = deadline(options);
  const { signal } = options;
  const accepted = await client.call<{ id: string }>("POST", path + "/" + action, {
    body: {}, signal, timeoutMs: until - Date.now(),
  });
  if (accepted.id !== id) throw new SandboxError("VMPal accepted a transition for a different sandbox.");
  const target = action === "pause" ? "paused" : action === "stop" ? "stopped" : "ready";
  await waitFor(client, path, id, target, until, signal);
}

export async function waitFor(client: Client, path: string, id: string, target: SandboxInfo["state"], until: number, signal?: AbortSignal): Promise<void> {
  for (;;) {
    signal?.throwIfAborted();
    const left = until - Date.now();
    if (left <= 0) throw new SandboxError("Timed out waiting for sandbox state " + target + ".");
    // Check for transitions that reverted to the original state with an error.
    const info = await get(client, path, Math.min(left, 35000), signal, target === "ready" ? "running" : target);
    if (info.id !== id) throw new SandboxError("VMPal returned a different sandbox ID.");
    if (target === "deleted") {
      // Both deleting and deleted map to state "deleted". Fleet reclaims lost sandboxes on reconnect.
      const status = info.status ?? info.state;
      if (status === "deleted" || status === "lost") return;
      if (status !== "deleting") throw new SandboxError(info.error ?? "VMPal could not confirm deletion.");
    } else {
      if (info.error) throw new SandboxError(info.error);
      if (info.state === target) return;
      if (!["creating", "pausing", "stopping"].includes(info.state)) {
        throw new SandboxError("Expected sandbox state " + target + ", got " + info.state + ".");
      }
    }
    await delay(Math.min(50, Math.max(0, until - Date.now())), undefined, { signal });
  }
}

export async function fork(client: Client, path: string, id: string, name: string | undefined, until: number, signal?: AbortSignal) {
  const child = await client.call<{ id: string; forked_from: string; status: string }>("POST", path + "/fork", {
    // No response bytes arrive until the server has copied the disk.
    body: { name, memory: false }, idleTimeoutMs: until - Date.now(), signal,
  });
  if (typeof child.id !== "string" || !/^[A-Za-z0-9_-]+$/.test(child.id) ||
      child.id.startsWith("vm_") || child.id === id || child.forked_from !== id) {
    throw new SandboxError("Invalid fork identity returned by VMPal.");
  }
  return child;
}

type Metadata = { id: string; name: string; status: string; created_at: string; updated_at: string };
function item(raw: Metadata): StorageItem {
  return { id: resource(raw.id), name: raw.name, status: raw.status, createdAt: raw.created_at, updatedAt: raw.updated_at };
}
export function image(raw: Metadata & { disk_mib: number }): Image {
  return { ...item(raw), diskMiB: raw.disk_mib };
}
export function volume(raw: Metadata & { type: "disk"; size_gib: number }): Volume {
  return { ...item(raw), type: raw.type, sizeGiB: raw.size_gib };
}

export async function capture(client: Client, path: string, name: string): Promise<Image> {
  if (resource(name).startsWith("vmpal-image-")) throw new SandboxError("Invalid image name.");
  const result = await client.call<{ id: string }>("POST", path + "/images", { body: { name }, idleTimeoutMs: 600_000 });
  try {
    return await lookup(client, "images", result.id, image);
  } catch (cause) {
    throw new SandboxError("Captured image " + result.id + ", but could not read it.", cause instanceof SandboxError ? cause.status : 0, { cause });
  }
}

export async function createVolume(client: Client, name: string, sizeGiB?: number): Promise<Volume> {
  if (resource(name).startsWith("vol_")) throw new SandboxError("Invalid volume name.");
  if (sizeGiB !== undefined && (!Number.isInteger(sizeGiB) || sizeGiB < 1 || sizeGiB > 512)) {
    throw new SandboxError("Volume size must be 1 to 512 GiB.");
  }
  return volume(await storage(client).call("POST", "/volumes", { body: { name, size_gib: sizeGiB } }));
}

function storage(client: Client): Client {
  if (!client.keyed) throw new SandboxError(storageKey);
  return client;
}

type Kind = "volumes" | "images";

export async function lookup<T, R>(client: Client, kind: Kind, id: string, decode: (raw: T) => R): Promise<R> {
  return decode(await storage(client).call<T>("GET", "/" + kind + "/" + resource(id), { again: true }));
}

export async function remove(client: Client, kind: Kind, id: string): Promise<void> {
  // A deleted name can be reused. Never replay a deletion.
  await storage(client).call("DELETE", "/" + kind + "/" + resource(id));
}

export async function list<T, R>(client: Client, kind: Kind, decode: (raw: T) => R): Promise<R[]> {
  storage(client);
  const seen = new Set<string>();
  const result: R[] = [];
  let cursor: string | null = null;
  do {
    const page: Record<Kind, T[]> & { next_cursor: string | null } = await client.call("GET", "/" + kind, {
      query: cursor ? { cursor } : {}, again: true,
    });
    result.push(...page[kind].map(decode));
    cursor = page.next_cursor;
    if (cursor && seen.has(cursor)) throw new SandboxError("VMPal returned a repeated " + kind + " list cursor.");
    if (cursor) seen.add(cursor);
  } while (cursor);
  return result;
}
