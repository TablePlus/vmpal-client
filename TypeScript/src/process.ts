import { SandboxError, type Client, type Query } from "./client.ts";
import { absolute, FleetProcess, toolbox } from "./fleet.ts";
import { logCursor, nextToolboxLogs, processTimeout, writeStdin } from "./process-io.ts";
import { PTY, type PTYOptions, startPTY } from "./pty.ts";
import { followProcess, type ProcessLogEvent } from "./process-stream.ts";
import { Command, type Result } from "./sandbox.ts";

export interface ProcessInfo {
  id: string;
  kind: "exec" | "code" | "pty" | "session";
  state: "starting" | "running" | "terminal";
  name: string | null;
  tag: string | null;
  sessionId: string | null;
  pid?: number;
  user: string | null;
  cwd: string;
  stdin: "open" | "closed";
  keepLogs: "on_exit_ttl" | "until_cleanup" | "none";
  argv?: string[];
  shellCommand?: string;
  shell: string | null;
  resolvedShell: string | null;
  code?: string;
  language: string | null;
  login?: boolean;
  terminal?: { cols: number; rows: number };
  timeoutMs?: number;
  createdAt: string;
  startedAt: string | null;
  exitedAt: string | null;
  reason: string | null;
  signal: string | null;
  exitCode?: number;
  truncatedHead: boolean;
  firstAvailableCursor: string;
  lastCursor: string;
}

export interface ProcessFrame {
  channel: string;
  cursor: string;
  data: string;
  /** Unix milliseconds. */
  timestamp: number;
}

export interface ProcessLogs {
  frames: ProcessFrame[];
  nextCursor: string;
  firstAvailableCursor: string;
  truncatedHead: boolean;
  eof: boolean;
}

export interface ProcessListOptions {
  tag?: string;
  name?: string;
  state?: ProcessInfo["state"];
  kind?: ProcessInfo["kind"];
  sessionId?: string;
  pid?: number;
}

export interface ProcessKillOptions {
  /** Defaults to SIGKILL. */
  signal?: string;
  /** Seconds to wait before sending escalateTo, which defaults to SIGKILL. */
  escalateAfter?: number;
  escalateTo?: string;
}

export interface ShellCommandOptions {
  name?: string;
  tag?: string;
  /** Seconds before termination. Zero (default) means no limit. */
  timeout?: number;
  stdin?: ProcessInfo["stdin"];
  keepLogs?: ProcessInfo["keepLogs"];
}

export interface ProcessOptions extends ShellCommandOptions {
  cwd?: string;
  env?: Record<string, string>;
  user?: string;
}

export interface ShellSessionOptions extends Omit<ProcessOptions, "stdin" | "keepLogs"> {
  shell?: string;
  login?: boolean;
}

function processID(value: string): string {
  if (typeof value !== "string" || !/^[A-Za-z0-9_-]+$/.test(value)) throw new SandboxError("Invalid process ID.");
  return value;
}

function processPath(sandbox: string, enabled: boolean): string {
  if (!enabled) throw new SandboxError("Process management requires a Linux image with a Settings or Fleet key.");
  return toolbox(sandbox) + "/processes";
}

async function launch(client: Client, base: string, fields: Record<string, unknown>, timeout = 0): Promise<string> {
  // Process starts have no idempotency key.
  const body = { ...fields, timeoutMs: processTimeout(timeout) };
  return processID((await client.call<{ id: string }>("POST", base, { body })).id);
}

function commandFields({ name, tag, stdin = "closed", keepLogs = "on_exit_ttl" }: ShellCommandOptions) {
  if (stdin !== "open" && stdin !== "closed") throw new SandboxError("stdin must be 'open' or 'closed'.");
  return { kind: "exec", name, tag, stdin, keepLogs };
}

/** A single process on the original sandbox connection. */
export class ProcessHandle {
  readonly id: string;
  protected readonly client: Client;
  protected readonly base: string;
  readonly #path: string;

  /** @internal */
  constructor(client: Client, base: string, id: string) {
    this.client = client;
    this.base = base;
    this.id = processID(id);
    this.#path = base + "/" + this.id;
  }

  async info(): Promise<ProcessInfo> {
    const info = await this.client.call<ProcessInfo>("GET", this.#path, { again: true });
    if (info.id !== this.id) throw new SandboxError("Unexpected process ID.");
    return info;
  }

  /** Read one page immediately. An expired cursor resumes at the oldest retained frame. */
  async logs({ cursor = "0", limit, encoding = "text", signal }: {
    cursor?: string; limit?: number; encoding?: "text" | "base64"; signal?: AbortSignal;
  } = {}): Promise<ProcessLogs> {
    if ((limit !== undefined && (!Number.isSafeInteger(limit) || limit < 1)) || !["text", "base64"].includes(encoding)) {
      throw new SandboxError("Invalid log options.");
    }
    const page = await nextToolboxLogs(this.client, this.#path, logCursor(cursor), encoding, signal, { wait: false, limit });
    return { ...page, truncatedHead: !!page.truncatedHead };
  }

  /** Follow output from this cursor, reconnecting up to twice after a dropped connection.
   * Break the loop or abort the signal to disconnect without killing the process. */
  streamLogs({ cursor = "0", encoding = "text", signal }: {
    cursor?: string; encoding?: "text" | "base64"; signal?: AbortSignal;
  } = {}): AsyncGenerator<ProcessLogEvent> {
    return followProcess(this.client, this.#path, this.id, cursor, encoding, signal);
  }

  /** Collect retained stdout and stderr independently of calls to logs(). */
  wait(): Promise<Result> {
    const reader = new FleetProcess(this.client, this.base, this.id);
    return new Command(this.base, [], reader, this.client).wait();
  }

  /** Send bytes or UTF-8 text to a command started with stdin set to "open". */
  writeStdin(data: string | Uint8Array): Promise<void> {
    return writeStdin(this.client, this.#path, data);
  }

  async closeStdin(): Promise<void> {
    await this.client.call("POST", this.#path + "/stdin", { body: { eof: true } });
  }

  async kill({ signal = "SIGKILL", escalateAfter = 0, escalateTo }: ProcessKillOptions = {}): Promise<void> {
    const escalateAfterMs = processTimeout(escalateAfter);
    if (escalateTo && !escalateAfterMs) throw new SandboxError("Escalation needs a positive delay.");
    const body = escalateAfterMs ? { signal, escalateAfterMs, escalateTo } : { signal };
    await this.client.call("POST", this.#path + "/signals", { body });
  }

  /** Stop the process and remove its record and logs. */
  async delete(): Promise<void> {
    await this.client.call("DELETE", this.#path);
  }
}

/** A persistent shell that retains its working directory and variables. */
export class ShellSession extends ProcessHandle {
  /** Verify this process is a shell session and return its current status. */
  async get(): Promise<ProcessInfo> {
    const info = await this.info();
    if (info.kind !== "session") throw new SandboxError("This process is not a shell session.");
    return info;
  }

  /** Stop the shell after verifying the session ID. */
  override async delete(): Promise<void> {
    await this.get();
    await super.delete();
  }

  async start(script: string, options: ShellCommandOptions = {}): Promise<ProcessHandle> {
    const body = { ...commandFields(options), sessionId: this.id, shellCommand: script };
    const id = await launch(this.client, this.base, body, options.timeout);
    return new ProcessHandle(this.client, this.base, id);
  }

  async run(script: string, options: Omit<ShellCommandOptions, "stdin"> = {}): Promise<Result> {
    return (await this.start(script, { ...options, stdin: "closed" })).wait();
  }
}

export class Processes {
  readonly #client: Client;
  readonly #sandbox: string;
  readonly #enabled: boolean;

  constructor(client: Client, sandbox: string, enabled: boolean) {
    this.#client = client;
    this.#sandbox = sandbox;
    this.#enabled = enabled;
  }

  get #base(): string { return processPath(this.#sandbox, this.#enabled); }

  async list({ name, kind, tag, sessionId, state, pid }: ProcessListOptions = {}): Promise<ProcessInfo[]> {
    const query: Query = {};
    for (const [key, value] of Object.entries({ name, kind, tag, sessionId, state, pid })) {
      if (value !== undefined) query[key] = value;
    }
    const { items } = await this.#client.call<{ items: ProcessInfo[] }>("GET", this.#base, { query, again: true });
    for (const item of items) processID(item.id);
    return items;
  }

  async get(id: string): Promise<ProcessInfo> { return this.connect(id).info(); }

  /** Restore a handle by ID without starting a command. */
  connect(id: string): ProcessHandle {
    return new ProcessHandle(this.#client, this.#base, id);
  }

  async start(argv: readonly string[], options: ProcessOptions = {}): Promise<ProcessHandle> {
    if (!Array.isArray(argv) || !argv[0] || argv.some(arg => typeof arg !== "string")) {
      throw new SandboxError("Use a program and arguments as an array of strings.");
    }
    const { cwd = "/workspace", env, user, timeout } = options;
    const body = { ...commandFields(options), argv, cwd: absolute(cwd), env, user };
    return this.connect(await launch(this.#client, this.#base, body, timeout));
  }

  /** Kill matching process groups and return their IDs. */
  async killAll({ tag, timeout = 0 }: { tag: string; timeout?: number }): Promise<string[]> {
    if (typeof tag !== "string" || !tag.trim()) throw new SandboxError("A process tag is required.");
    const body = { tag, timeoutMs: processTimeout(timeout) };
    const result = await this.#client.call<{ processIds: string[] }>("POST", this.#base + ":kill", { body });
    return result.processIds;
  }

  async createSession({ name, tag, env, user, cwd = "/workspace", shell, login = false, timeout }: ShellSessionOptions = {}): Promise<ShellSession> {
    const body = { kind: "session", name, tag, cwd: absolute(cwd), env, user, shell, login };
    return this.connectSession(await launch(this.#client, this.#base, body, timeout));
  }

  connectSession(id: string): ShellSession {
    return new ShellSession(this.#client, this.#base, id);
  }
}

export class Terminals {
  readonly #client: Client;
  readonly #sandbox: string;
  readonly #enabled: boolean;
  readonly #processes: Processes;

  constructor(client: Client, sandbox: string, enabled: boolean) {
    this.#client = client;
    this.#sandbox = sandbox;
    this.#enabled = enabled;
    this.#processes = new Processes(client, sandbox, enabled);
  }

  start(options?: PTYOptions): Promise<PTY> {
    return startPTY(this.#client, this.#sandbox, this.#enabled, options);
  }

  list(): Promise<ProcessInfo[]> { return this.#processes.list({ kind: "pty" }); }

  async get(id: string): Promise<ProcessInfo> {
    const info = await this.#processes.get(id);
    if (info.kind !== "pty") throw new SandboxError("This process is not a terminal.");
    return info;
  }

  /** Omit cursor to read all retained bytes, or pass the previous terminal's cursor. */
  async connect(id: string, { cursor = "0" }: { cursor?: string } = {}): Promise<PTY> {
    logCursor(cursor);
    const info = await this.get(id);
    return new PTY(this.#client, processPath(this.#sandbox, this.#enabled), info.id, cursor);
  }

  async delete(id: string): Promise<void> {
    await (await this.connect(id)).delete();
  }
}
