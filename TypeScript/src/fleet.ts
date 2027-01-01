import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import fs from "node:fs/promises";
import path from "node:path";
import { nextToolboxLogs, processTimeout, type LogPage } from "./process-io.ts";
import { SandboxError, type Client, type TransferOptions, type Write } from "./client.ts";
import type { Answer, CreateOptions, SandboxInfo, StartOptions } from "./sandbox.ts";
import { pack, unpack } from "./tar.ts";

interface Box {
  id: string;
  class?: string;
  persistent?: boolean;
  labels?: Record<string, string>;
  user?: string | null;
  created_at?: string;
  name?: string;
  status: string;
  image?: { name?: string; id?: string };
  image_ref?: string;
  cpu?: number;
  memory_mib?: number;
  disk_mib?: number;
  lifecycle_policy?: { idle_expiry_seconds?: number; timeout_seconds?: number; wake_on_request?: boolean; on_timeout?: string | null; on_idle_timeout?: string | null };
  error?: string | null;
}

export function validID(id: string): string {
  if (typeof id !== "string" || !id || id === "." || id === ".." || id.includes("/")) throw new SandboxError("Invalid sandbox or process ID.");
  return id;
}

export function info(box: Box | (SandboxInfo & { class: "vm" })): SandboxInfo {
  if ("state" in box) return box;
  const { id, name, status, error } = box;
  const state = status === "running" ? "ready"
    : ["queued", "pending", "assigned", "booting"].includes(status) ? "creating"
    : status === "paused" || status === "pausing" || status === "stopped" || status === "stopping" ? status
    : ["deleting", "deleted"].includes(status) ? "deleted" : "failed";
  return {
    id: validID(id), name, state, status, class: box.class, created: box.created_at, created_at: box.created_at,
    image: box.image_ref ?? box.image?.name ?? box.image?.id ?? "", network: "unknown",
    cpus: box.cpu === undefined ? undefined : box.cpu * 2, memoryMB: box.memory_mib,
    diskGB: box.disk_mib === undefined ? undefined : box.disk_mib / 1024,
    idleSeconds: box.lifecycle_policy?.idle_expiry_seconds, lifetimeSeconds: box.lifecycle_policy?.timeout_seconds,
    persistent: box.persistent, labels: box.labels, user: box.user ?? undefined,
    wakeOnRequest: box.lifecycle_policy?.wake_on_request, onTimeout: box.lifecycle_policy?.on_timeout ?? undefined,
    onIdleTimeout: box.lifecycle_policy?.on_idle_timeout ?? undefined,
    error: error ?? (state === "failed" ? `The sandbox is ${status}.` : undefined),
  };
}

export function policy(client: Client, allowDomains: readonly string[] = [], secrets: readonly string[] = [], network = "off") {
  for (const [name, values] of [["allowDomains", allowDomains], ["secrets", secrets]] as const) {
    if (!Array.isArray(values) || values.some(value => typeof value !== "string" || !value.trim())) {
      throw new SandboxError(name + " must be a list of nonempty strings.");
    }
  }
  if (secrets.some(name => !/^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(name))) {
    throw new SandboxError("Use variable names only in secrets. Keep their values on the host.");
  }
  if (!allowDomains.length) {
    if (secrets.length) throw new SandboxError("Specify allowDomains when requesting secrets.");
    return undefined;
  }
  if (network !== "off") throw new SandboxError("Use allowDomains on its own without network='internet'.");
  if (!client.keyed) throw new SandboxError("For allowDomains or secrets, set VMPAL_V1_API_URL and VMPAL_API_KEY from Settings or Fleet.");
  return { network_policy: { block_all: true, allow_domains: allowDomains }, secrets: secrets.length ? secrets : undefined };
}

export async function create(client: Client, image: string, options: CreateOptions, policyFields: ReturnType<typeof policy>,
  deadline: number): Promise<SandboxInfo> {
  const { name, cpus, memoryMB, diskGB, platform, network = "off", idleSeconds = 1800, lifetimeSeconds = 43200, timeout = 600 } = options;
  if (network !== "off" && network !== "internet") throw new SandboxError("network must be off or internet.");
  if (!Number.isFinite(timeout) || timeout <= 0) throw new SandboxError("timeout must be positive.");
  const body = {
    image, name, cpu_arch: platform?.replace(/^linux\//, ""), memory_mib: memoryMB,
    cpu: cpus === undefined ? undefined : cpus / 2,
    disk_mib: diskGB === undefined ? undefined : diskGB * 1024,
    ...(policyFields ?? (network === "off" ? { network_policy: { block_all: true } } : {})),
    persistent: options.persistent, env: options.env, labels: options.labels, user: options.user,
    volumes: options.volumes?.map(({ volume, mountPath }) => ({ volume, mount_path: mountPath })),
    lifecycle_policy: {
      idle_expiry_seconds: idleSeconds, timeout_seconds: lifetimeSeconds, wake_on_request: options.wakeOnRequest,
      on_timeout: options.onTimeout, on_idle_timeout: options.onIdleTimeout,
    },
    idempotency_key: options.idempotencyKey ?? randomUUID(), wait_seconds: 0, create_timeout_seconds: Math.ceil(timeout),
  };
  return info(await client.submitCreate<Box>("/sandboxes", body, deadline, options.capacityRetry, options.signal));
}

export async function get(client: Client, sandbox: string, timeoutMs?: number, signal?: AbortSignal, target?: string): Promise<SandboxInfo> {
  // A transition may roll back to a stable state with an error. Keep the server
  // wait short, but leave the transport enough time for a Fleet round trip.
  const query = timeoutMs === undefined ? undefined : {
    wait: target ?? "running", timeout_ms: Math.max(0, Math.min(target && target !== "deleted" ? 1000 : 25000, timeoutMs - 250)),
  };
  return info(await client.call<Box>("GET", sandbox, { query, again: true, timeoutMs, signal }));
}

export async function list(client: Client): Promise<SandboxInfo[]> {
  const result: SandboxInfo[] = [];
  const seen = new Set<string>();
  let cursor: string | null = null;
  do {
    const page: { sandboxes: Box[]; next_cursor: string | null } = await client.call("GET", "/sandboxes", {
      query: cursor ? { cursor } : {}, again: true,
    });
    result.push(...page.sandboxes.map(info));
    if (page.next_cursor && seen.has(page.next_cursor)) throw new SandboxError("VMPal returned a repeated sandbox list cursor.");
    cursor = page.next_cursor;
    if (cursor) seen.add(cursor);
  } while (cursor);
  return result;
}

export async function connect(client: Client, name: string): Promise<string> {
  // The API resolves IDs only. A name can occur on more than one host.
  if (/^[a-zA-Z0-9_-]+$/.test(name) && name !== "search" && name !== "batch-wait") {
    try {
      return (await get(client, `/sandboxes/${name}`)).id;
    } catch (error) {
      if (!(error instanceof SandboxError && [400, 404].includes(error.status))) throw error;
    }
  }
  const matches = (await list(client)).filter((box) => box.name === name && box.state !== "deleted");
  if (!matches.length) throw new SandboxError(`There is no sandbox named ${name}.`, 404);
  if (matches.length > 1) throw new SandboxError(`Several sandboxes are named ${name}. Use an ID instead.`, 409);
  return matches[0]!.id;
}

// Always send the client key to the configured origin, even if a response supplies a toolbox URL.
export function toolbox(sandbox: string): string {
  return sandbox.replace(/^\/sandboxes\//, "/toolbox/");
}

interface ProcessInfo {
  id: string;
  state: string;
  reason?: string;
  exitCode?: number;
  signal?: string;
  startedAt: string;
  exitedAt: string;
  logs?: LogPage;
}

export class FleetProcess {
  readonly #client: Client;
  readonly id: string;
  readonly #path: string;
  #initial?: ProcessInfo;
  #cursor = "0";
  #cancelled = false;

  constructor(client: Client, path: string, id: string, process?: ProcessInfo) {
    this.#client = client;
    this.id = validID(id);
    this.#path = `${path}/${encodeURIComponent(this.id)}`;
    this.#initial = process;
  }

  static async start(client: Client, sandbox: string, argv: string[], options: StartOptions, wait: number, signal?: AbortSignal): Promise<FleetProcess> {
    const { cwd, env, user, stdin, timeout = 600, outputLimit } = options;
    if (outputLimit !== undefined) throw new SandboxError("Fleet keeps its own log limit. Omit outputLimit.");
    const path = toolbox(sandbox) + "/processes";
    const body = {
      kind: "exec", argv, cwd: absolute(cwd ?? "/workspace"), env, user, stdin: stdin ? "open" : "closed",
      timeoutMs: processTimeout(timeout),
    };
    // A toolbox process has no idempotency key. Never retry a launch.
    const process = await client.call<ProcessInfo>("POST", path, {
      body, signal, query: { waitMs: stdin ? 0 : wait * 1000, logs: "text" },
    });
    const job = new FleetProcess(client, path, process.id, process);
    if (stdin && process.state !== "terminal") {
      try {
        await client.call("POST", job.#path + "/stdin", { body: { data: stdin, eof: true } });
      } catch (error) {
        if (!(error instanceof SandboxError && error.status === 409)) {
          await job.cancel().catch(() => {});
          throw error;
        }
      }
    }
    return job;
  }

  async running(): Promise<boolean> {
    return (await this.#client.call<ProcessInfo>("GET", this.#path, { again: true })).state !== "terminal";
  }

  async cancel(): Promise<void> {
    if (this.#cancelled || this.#initial?.state === "terminal") return;
    try {
      await this.#client.call("POST", this.#path + "/signals", { body: { signal: "SIGTERM", escalateAfterMs: 5000 } });
      this.#cancelled = true;
    } catch (error) {
      if (!(error instanceof SandboxError && error.status === 409)) throw error;
    }
  }

  async read(signal?: AbortSignal): Promise<Answer> {
    const initial = this.#initial;
    this.#initial = undefined;
    const page = initial?.logs ?? await nextToolboxLogs(this.#client, this.#path, this.#cursor, "text", signal);
    const frames: NonNullable<Answer["frames"]> = [];
    for (const { channel, data } of page.frames) {
      if (channel === "stdout" || channel === "stderr") frames.push({ channel, data });
    }
    const answer: Answer = {
      jobId: this.id, state: "running", frames,
      truncated: page.truncatedHead || (this.#cursor !== "0" && BigInt(page.firstAvailableCursor) > BigInt(this.#cursor)),
    };
    this.#cursor = page.nextCursor;
    if (!page.eof) return answer;
    const ended = initial?.state === "terminal" ? initial : await this.#client.call<ProcessInfo>("GET", this.#path, { again: true, signal });
    const state = ended.reason === "timed_out" ? "timedOut" : this.#cancelled ? "cancelled"
      : ended.exitCode === 0 ? "succeeded" : "failed";
    return {
      ...answer, state, exitCode: ended.exitCode,
      reason: state === "timedOut" ? "Timed out" : state === "cancelled" ? "Cancelled" : ended.signal ?? "",
      durationSeconds: (Date.parse(ended.exitedAt) - Date.parse(ended.startedAt)) / 1000 || 0,
    };
  }
}

export function absolute(file: string): string {
  if (!file || /[\r\n\0]/.test(file) || file.split("/").includes("..")) throw new SandboxError("Invalid sandbox path.");
  return path.posix.resolve("/workspace", file);
}

export function read(client: Client, sandbox: string, file: string, options?: TransferOptions): AsyncGenerator<Buffer> {
  return client.download(toolbox(sandbox) + "/files/download", { path: absolute(file) }, options);
}

export function write(client: Client, sandbox: string, file: string, send: (write: Write) => Promise<void>, options?: TransferOptions): Promise<void> {
  return client.upload(toolbox(sandbox) + "/files/upload", { path: absolute(file), atomic: "true" }, send, true, options);
}

// Only directories need tar in the guest. Keep the staging archive separate from the user's files.
async function archive(client: Client, sandbox: string, work: (file: string) => Promise<void>): Promise<void> {
  const file = `/tmp/vmpal-${randomUUID()}.tar`;
  try {
    await work(file);
  } finally {
    await client.call("DELETE", toolbox(sandbox) + "/files", { query: { path: file }, again: true }).catch(() => {});
  }
}

async function tar(client: Client, sandbox: string, args: string[], signal?: AbortSignal): Promise<void> {
  // Request the process ID immediately so cancellation can interrupt a long tar operation.
  const command = await FleetProcess.start(client, sandbox, ["tar", ...args], { cwd: "/" }, signal ? 0 : 25, signal);
  let result: Answer;
  try {
    do {
      signal?.throwIfAborted();
      result = await command.read(signal);
    } while (result.state === "running");
  } catch (error) {
    await command.cancel().catch(() => {});
    signal?.throwIfAborted();
    throw error;
  }
  if (result.state !== "succeeded") throw new SandboxError("Couldn't copy the folder. The sandbox image needs tar.");
}

export async function upload(client: Client, sandbox: string, item: string, folder: string, name: string, options: TransferOptions): Promise<void> {
  const { signal } = options;
  const target = absolute(folder);
  if (name) {
    const file = path.posix.join(target, name);
    const source = await fs.open(item, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
    try {
      const mode = ((await source.stat()).mode & 0o777).toString(8);
      await write(client, sandbox, file, async (send) => {
        for await (const part of source.createReadStream({ signal })) await send(part);
      }, options);
      await client.call("POST", toolbox(sandbox) + "/files/permissions", { query: { path: file, mode }, signal });
    } finally {
      await source.close();
    }
    return;
  }
  await archive(client, sandbox, async (file) => {
    await write(client, sandbox, file, (send) => pack(item, "", send), options);
    await client.call("POST", toolbox(sandbox) + "/files/folder", { query: { path: target }, signal });
    await tar(client, sandbox, ["-xf", file, "-C", target], signal);
  });
}

export async function download(client: Client, sandbox: string, source: string, staging: string, options: TransferOptions): Promise<void> {
  const { signal } = options;
  const file = absolute(source);
  const stat = await client.call<{ isDir: boolean; permissions: string }>("GET", toolbox(sandbox) + "/files/info", {
    query: { path: file }, again: true, signal,
  });
  const target = path.join(staging, "item");
  if (!stat.isDir) {
    const mode = parseInt(stat.permissions, 8) & 0o777;
    await fs.writeFile(target, read(client, sandbox, file, options), { flag: "wx", mode });
    return;
  }
  if (file === "/") throw new SandboxError("Choose a folder inside the sandbox to download.");
  await fs.mkdir(target);
  await archive(client, sandbox, async (temp) => {
    await tar(client, sandbox, ["-cf", temp, "-C", file, "."], signal);
    await unpack(read(client, sandbox, temp, options), target);
  });
}
