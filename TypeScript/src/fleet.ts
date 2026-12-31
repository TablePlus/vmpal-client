import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import fs from "node:fs/promises";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { client, SandboxError, type Write } from "./client.ts";
import type { Answer, CreateOptions, SandboxInfo, StartOptions } from "./sandbox.ts";
import { pack, unpack } from "./tar.ts";

interface Box {
  id: string;
  name?: string;
  status: string;
  image?: { name?: string; id?: string };
  image_ref?: string;
  cpu?: number;
  memory_mib?: number;
  disk_mib?: number;
  lifecycle_policy?: { idle_expiry_seconds?: number; timeout_seconds?: number };
  error?: string | null;
}

function validID(id: string): string {
  if (!id || id === "." || id === ".." || id.includes("/")) throw new SandboxError("Invalid sandbox or process ID.");
  return id;
}

function info(box: Box): SandboxInfo {
  const { id, name, status, error } = box;
  const state = status === "running" ? "ready"
    : ["queued", "pending", "assigned", "booting"].includes(status) ? "creating"
    : ["deleting", "deleted"].includes(status) ? "deleted" : "failed";
  return {
    id: validID(id), name, state, status, image: box.image_ref ?? box.image?.name ?? box.image?.id ?? "", network: "unknown",
    cpus: box.cpu === undefined ? undefined : box.cpu * 2, memoryMB: box.memory_mib,
    diskGB: box.disk_mib === undefined ? undefined : box.disk_mib / 1024,
    idleSeconds: box.lifecycle_policy?.idle_expiry_seconds, lifetimeSeconds: box.lifecycle_policy?.timeout_seconds,
    error: error ?? (state === "failed" ? `The sandbox is ${status}.` : undefined),
  };
}

export async function create(image: string, options: CreateOptions): Promise<SandboxInfo> {
  const { name, cpus, memoryMB, diskGB, platform, network = "off", idleSeconds = 1800, lifetimeSeconds = 43200, timeout = 600 } = options;
  if (network !== "off" && network !== "internet") throw new SandboxError("network must be off or internet.");
  if (!Number.isFinite(timeout) || timeout <= 0) throw new SandboxError("timeout must be positive.");
  const body = {
    image, name, cpu_arch: platform?.replace(/^linux\//, ""), memory_mib: memoryMB,
    cpu: cpus === undefined ? undefined : cpus / 2,
    disk_mib: diskGB === undefined ? undefined : diskGB * 1024,
    network_policy: network === "off" ? { block_all: true } : undefined,
    lifecycle_policy: { idle_expiry_seconds: idleSeconds, timeout_seconds: lifetimeSeconds },
    idempotency_key: randomUUID(), wait_seconds: 0, create_timeout_seconds: Math.ceil(timeout),
  };
  return info(await client.call<Box>("POST", "/sandboxes", { body, again: true, timeoutMs: timeout * 1000 }));
}

export async function get(sandbox: string, timeoutMs?: number): Promise<SandboxInfo> {
  const query = timeoutMs === undefined ? undefined : { wait: "running", timeout_ms: Math.max(0, Math.min(25000, timeoutMs - 250)) };
  return info(await client.call<Box>("GET", sandbox, { query, again: true, timeoutMs }));
}

export async function list(): Promise<SandboxInfo[]> {
  const result: SandboxInfo[] = [];
  let cursor: string | null = null;
  do {
    const page: { sandboxes: Box[]; next_cursor: string | null } = await client.call("GET", "/sandboxes", {
      query: cursor ? { cursor } : {}, again: true,
    });
    result.push(...page.sandboxes.map(info));
    if (page.next_cursor && page.next_cursor === cursor) throw new SandboxError("VMPal returned a repeated sandbox list cursor.");
    cursor = page.next_cursor;
  } while (cursor);
  return result;
}

export async function connect(name: string): Promise<string> {
  // The API resolves IDs only. A name can occur on more than one host.
  if (/^[a-zA-Z0-9_-]+$/.test(name) && name !== "search" && name !== "batch-wait") {
    try {
      return (await get(`/sandboxes/${name}`)).id;
    } catch (error) {
      if (!(error instanceof SandboxError && [400, 404].includes(error.status))) throw error;
    }
  }
  const matches = (await list()).filter((box) => box.name === name && box.state !== "deleted");
  if (!matches.length) throw new SandboxError(`There is no sandbox named ${name}.`, 404);
  if (matches.length > 1) throw new SandboxError(`Several sandboxes are named ${name}. Use an ID instead.`, 409);
  return matches[0]!.id;
}

// Always send the client key to the configured origin, even if a response supplies a toolbox URL.
function toolbox(sandbox: string): string {
  return sandbox.replace(/^\/sandboxes\//, "/toolbox/");
}

interface Logs {
  frames: { channel: "stdout" | "stderr"; data: string }[];
  nextCursor: string;
  firstAvailableCursor: string;
  truncatedHead?: boolean;
  eof: boolean;
}

interface ProcessInfo {
  id: string;
  state: string;
  reason?: string;
  exitCode?: number;
  signal?: string;
  startedAt: string;
  exitedAt: string;
  logs?: Logs;
}

export class FleetProcess {
  readonly id: string;
  readonly #path: string;
  #initial?: ProcessInfo;
  #cursor = "0";
  #cancelled = false;

  private constructor(path: string, process: ProcessInfo) {
    this.id = validID(process.id);
    this.#path = `${path}/${encodeURIComponent(this.id)}`;
    this.#initial = process;
  }

  static async start(sandbox: string, argv: string[], options: StartOptions, wait: number): Promise<FleetProcess> {
    const { cwd, env, user, stdin, timeout = 600, outputLimit } = options;
    if (outputLimit !== undefined) throw new SandboxError("Fleet keeps its own log limit. Omit outputLimit.");
    const path = toolbox(sandbox) + "/processes";
    const body = {
      kind: "exec", argv, cwd: absolute(cwd ?? "/workspace"), env, user, stdin: stdin ? "open" : "closed",
      timeoutMs: Math.ceil(timeout * 1000),
    };
    // A toolbox process has no idempotency key. Never retry a launch.
    const process = await client.call<ProcessInfo>("POST", path, {
      body, query: { waitMs: stdin ? 0 : wait * 1000, logs: "text" },
    });
    const job = new FleetProcess(path, process);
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
    return (await client.call<ProcessInfo>("GET", this.#path, { again: true })).state !== "terminal";
  }

  async cancel(): Promise<void> {
    if (this.#cancelled || this.#initial?.state === "terminal") return;
    try {
      await client.call("POST", this.#path + "/signals", { body: { signal: "SIGTERM", escalateAfterMs: 5000 } });
      this.#cancelled = true;
    } catch (error) {
      if (!(error instanceof SandboxError && error.status === 409)) throw error;
    }
  }

  async #logs(): Promise<Logs> {
    const read = (cursor: string) => client.call<Logs>("GET", this.#path + "/logs", { query: { cursor }, again: true });
    try {
      return await read(this.#cursor);
    } catch (error) {
      // If the cursor expired, zero starts at the first remaining frame.
      if (!(error instanceof SandboxError && error.status === 409 && this.#cursor !== "0")) throw error;
      return read("0");
    }
  }

  async read(): Promise<Answer> {
    const initial = this.#initial;
    this.#initial = undefined;
    const page = initial?.logs ?? await this.#logs();
    const answer: Answer = {
      jobId: this.id, state: "running", frames: page.frames,
      truncated: this.#cursor === "0" ? page.truncatedHead : Number(page.firstAvailableCursor) > Number(this.#cursor),
    };
    this.#cursor = page.nextCursor;
    if (!page.eof) {
      if (!initial && !page.frames.length) await delay(250);
      return answer;
    }
    const ended = initial?.state === "terminal" ? initial : await client.call<ProcessInfo>("GET", this.#path, { again: true });
    const state = ended.reason === "timed_out" ? "timedOut" : this.#cancelled ? "cancelled"
      : ended.exitCode === 0 ? "succeeded" : "failed";
    return {
      ...answer, state, exitCode: ended.exitCode,
      reason: state === "timedOut" ? "Timed out" : state === "cancelled" ? "Cancelled" : ended.signal ?? "",
      durationSeconds: (Date.parse(ended.exitedAt) - Date.parse(ended.startedAt)) / 1000 || 0,
    };
  }
}

function absolute(file: string): string {
  if (!file || /[\r\n\0]/.test(file) || file.split("/").includes("..")) throw new SandboxError("Invalid sandbox path.");
  return path.posix.resolve("/workspace", file);
}

export function read(sandbox: string, file: string): AsyncGenerator<Buffer> {
  return client.download(toolbox(sandbox) + "/files/download", { path: absolute(file) });
}

export function write(sandbox: string, file: string, send: (write: Write) => Promise<void>): Promise<void> {
  return client.upload(toolbox(sandbox) + "/files/upload", { path: absolute(file), atomic: "true" }, send, true);
}

// Only directories need tar in the guest. Keep the staging archive separate from the user's files.
async function archive(sandbox: string, work: (file: string) => Promise<void>): Promise<void> {
  const file = `/tmp/vmpal-${randomUUID()}.tar`;
  try {
    await work(file);
  } finally {
    await client.call("DELETE", toolbox(sandbox) + "/files", { query: { path: file }, again: true }).catch(() => {});
  }
}

async function tar(sandbox: string, args: string[]): Promise<void> {
  const command = await FleetProcess.start(sandbox, ["tar", ...args], { cwd: "/" }, 25);
  let result: Answer;
  do {
    result = await command.read();
  } while (result.state === "running");
  if (result.state !== "succeeded") throw new SandboxError("Couldn't copy the folder. The sandbox image needs tar.");
}

export async function upload(sandbox: string, item: string, folder: string, name: string): Promise<void> {
  const target = absolute(folder);
  if (name) {
    const file = path.posix.join(target, name);
    const source = await fs.open(item, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
    try {
      const mode = ((await source.stat()).mode & 0o777).toString(8);
      await write(sandbox, file, async (send) => {
        for await (const part of source.createReadStream()) await send(part);
      });
      await client.call("POST", toolbox(sandbox) + "/files/permissions", { query: { path: file, mode } });
    } finally {
      await source.close();
    }
    return;
  }
  await archive(sandbox, async (file) => {
    await write(sandbox, file, (send) => pack(item, "", send));
    await client.call("POST", toolbox(sandbox) + "/files/folder", { query: { path: target } });
    await tar(sandbox, ["-xf", file, "-C", target]);
  });
}

export async function download(sandbox: string, source: string, staging: string): Promise<void> {
  const file = absolute(source);
  const stat = await client.call<{ isDir: boolean; permissions: string }>("GET", toolbox(sandbox) + "/files/info", {
    query: { path: file }, again: true,
  });
  const target = path.join(staging, "item");
  if (!stat.isDir) {
    const mode = parseInt(stat.permissions, 8) & 0o777;
    await fs.writeFile(target, read(sandbox, file), { flag: "wx", mode });
    return;
  }
  if (file === "/") throw new SandboxError("Choose a folder inside the sandbox to download.");
  await fs.mkdir(target);
  await archive(sandbox, async (temp) => {
    await tar(sandbox, ["-cf", temp, "-C", file, "."]);
    await unpack(read(sandbox, temp), target);
  });
}
