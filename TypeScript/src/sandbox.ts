import { randomUUID } from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";
import { CHUNK, SandboxError, client, fleetMode, type Write } from "./client.ts";
import * as fleet from "./fleet.ts";
import { merge, pack, unpack } from "./tar.ts";

// Under the 30 to 100 s that proxies and MCP clients give an answer.
const WAIT = 25;

export interface CreateOptions {
  /** "off" (none at all) or "internet" (public addresses only, never this computer or its network). */
  network?: "off" | "internet";
  name?: string;
  cpus?: number;
  memoryMB?: number;
  diskGB?: number;
  /** linux/arm64 or linux/amd64. */
  platform?: string;
  /** Seconds without use after which it goes (1800). */
  idleSeconds?: number;
  /** Seconds after which it goes in any case (43200). */
  lifetimeSeconds?: number;
  /** Keep a native sandbox after this program exits. Fleet and Daytona sandboxes always use their time limits. */
  keep?: boolean;
  /** Seconds to wait for it. An image's first use downloads it. */
  timeout?: number;
}

export interface StartOptions {
  cwd?: string;
  env?: Record<string, string>;
  user?: string;
  stdin?: string;
  /** Seconds, after which it's ended (state timedOut): 600. */
  timeout?: number;
  outputLimit?: number;
}

export interface ExecOptions extends StartOptions {
  /** Throw CommandFailed unless it succeeds. */
  check?: boolean;
  /** Output as it comes. */
  onStdout?: (text: string) => void;
  onStderr?: (text: string) => void;
  /** Ends the command. */
  signal?: AbortSignal;
}

/** How a command ended. */
export interface Result {
  ok: boolean;
  /** null when it never ran to its end (the sandbox went, or the command couldn't start). */
  exitCode: number | null;
  stdout: string;
  stderr: string;
  state: "succeeded" | "failed" | "timedOut" | "cancelled" | "outOfMemory" | "denied" | "lost";
  reason: string;
  seconds: number;
  /** Output came faster than it was read, past outputLimit: its oldest part is missing. */
  truncated: boolean;
}

export interface SandboxInfo {
  id: string;
  name?: string;
  image: string;
  state: "creating" | "ready" | "failed" | "deleted";
  network: string;
  error?: string;
  endReason?: string;
  [key: string]: unknown;
}

export interface Answer {
  truncated?: boolean;
  frames?: { channel: "stdout" | "stderr"; data: string }[];
  jobId: string;
  state: Result["state"] | "starting" | "running";
  exitCode?: number;
  reason?: string;
  durationSeconds?: number;
  stdout?: string;
  stderr?: string;
  stdoutOffset?: number;
  stderrOffset?: number;
  stdoutSkipped?: number;
  stderrSkipped?: number;
}

/** A command run with check didn't end with exit status 0. */
export class CommandFailed extends SandboxError {
  readonly command: string[];
  readonly result: Result;

  constructor(command: string[], result: Result) {
    const tail = result.stderr.trim().slice(-2000);
    super(`${command.join(" ").slice(0, 200)}: ${result.reason || `exit status ${result.exitCode}`}${tail ? `\n${tail}` : ""}`);
    this.name = "CommandFailed";
    this.command = command;
    this.result = result;
  }
}

/** A command that Sandbox.start started. */
export class Command {
  readonly id: string;
  readonly command: string[];
  readonly #path: string;
  readonly #fleet?: fleet.FleetProcess;
  readonly #text = { stdout: "", stderr: "" };
  readonly #offsets = { stdout: 0, stderr: 0 };
  readonly #new: ["stdout" | "stderr", string][] = [];
  #truncated = false;
  #result: Result | undefined;

  /** @internal */
  constructor(sandbox: string, command: string[], answer: Answer | fleet.FleetProcess) {
    this.id = answer instanceof fleet.FleetProcess ? answer.id : answer.jobId;
    this.command = command;
    this.#path = `${sandbox}/exec/${encodeURIComponent(this.id)}`;
    if (answer instanceof fleet.FleetProcess) this.#fleet = answer;
    else this.#take(answer);
  }

  #take(answer: Answer): void {
    this.#truncated ||= Boolean(answer.truncated);
    for (const { channel, data } of answer.frames ?? []) {
      this.#text[channel] += data;
      this.#new.push([channel, data]);
    }
    for (const name of ["stdout", "stderr"] as const) {
      const text = answer[name];
      if (text) {
        this.#text[name] += text;
        this.#new.push([name, text]);
      }
      this.#offsets[name] = answer[`${name}Offset`] ?? this.#offsets[name];
      this.#truncated ||= Boolean(answer[`${name}Skipped`]);
    }
    if (answer.state === "starting" || answer.state === "running") return;
    this.#result = {
      ok: answer.state === "succeeded",
      exitCode: answer.exitCode ?? null,
      ...this.#text,
      state: answer.state,
      reason: answer.reason ?? "",
      seconds: answer.durationSeconds ?? 0,
      truncated: this.#truncated,
    };
  }

  async running(): Promise<boolean> {
    if (!this.#result && this.#fleet) return this.#fleet.running();
    if (!this.#result) this.#take(await client.call("GET", this.#path, { query: this.#offsets, again: true }));
    return !this.#result;
  }

  /** Its output as it comes: ["stdout", text] or ["stderr", text], until it ends. */
  async *output(): AsyncGenerator<["stdout" | "stderr", string]> {
    for (;;) {
      for (let next = this.#new.shift(); next; next = this.#new.shift()) yield next;
      if (this.#result) return;
      if (this.#fleet) this.#take(await this.#fleet.read());
      else this.#take(await client.call("GET", this.#path, { query: this.#offsets, wait: WAIT, again: true }));
    }
  }

  /** Waits for its end, giving output to onStdout and onStderr as it comes. */
  async wait({ onStdout, onStderr }: Pick<ExecOptions, "onStdout" | "onStderr"> = {}): Promise<Result> {
    for await (const [name, text] of this.output()) (name === "stdout" ? onStdout : onStderr)?.(text);
    return this.#result!;
  }

  /** Ends it: SIGTERM, then SIGKILL 5 seconds later. */
  async cancel(): Promise<Result> {
    await this.askToEnd();
    return this.wait();
  }

  /** @internal */
  async askToEnd(): Promise<void> {
    if (this.#result) return;
    if (this.#fleet) return this.#fleet.cancel();
    await client.call("POST", `${this.#path}/cancel`, { again: true });
  }
}

/** A sandbox's files. Its paths are absolute, or relative to /workspace. */
export class Files {
  readonly #path: string;

  /** @internal */
  constructor(sandbox: string) {
    this.#path = sandbox;
  }

  async read(path: string): Promise<Buffer> {
    const parts: Buffer[] = [];
    const content = fleetMode() ? fleet.read(this.#path, path) : client.download(`${this.#path}/file`, { path });
    for await (const part of content) parts.push(part);
    return Buffer.concat(parts);
  }

  async readText(path: string): Promise<string> {
    return (await this.read(path)).toString();
  }

  /** Writes a file, making its folders. */
  async write(path: string, content: string | Uint8Array): Promise<void> {
    const data = typeof content === "string" ? Buffer.from(content) : content;
    const send = async (write: Write) => {
      for (let start = 0; start < data.length; start += CHUNK) await write(data.subarray(start, start + CHUNK));
    };
    if (fleetMode()) return fleet.write(this.#path, path, send);
    await client.upload(`${this.#path}/file`, { path }, send);
  }

  /**
   * Copies in from this computer: a folder's contents into a folder, or a file as destination (or into it, when it ends with
   * /). Links stay links.
   */
  async upload(source: string, destination = "/workspace"): Promise<void> {
    const item = await fs.realpath(source);
    let folder = destination;
    let name = "";
    if (!(await fs.stat(item)).isDirectory()) {
      const target = path.posix.resolve("/workspace", destination);
      const into = destination.endsWith("/") || (fleetMode() && destination === "/workspace");
      folder = into ? target : path.posix.dirname(target);
      name = into ? path.basename(path.resolve(source)) : path.posix.basename(target);
      if (!name) throw new TypeError("destination names a file, or a folder with / at its end.");
    }
    if (fleetMode()) return fleet.upload(this.#path, item, folder, name);
    await client.upload(`${this.#path}/archive`, { path: folder }, (write) => pack(item, name, write));
  }

  /**
   * Copies out to this computer: a folder's contents into a folder, a file as a file. Files of the same names are replaced, and
   * nothing else is removed. Links stay links.
   */
  async download(source: string, destination: string): Promise<void> {
    const target = path.resolve(destination);
    const parent = path.dirname(target);
    await fs.mkdir(parent, { recursive: true });
    // Beside the destination, so the last step is a move on the same drive.
    const staging = await fs.mkdtemp(path.join(parent, ".vmpal-copy-"));
    try {
      if (fleetMode()) await fleet.download(this.#path, source, staging);
      else await unpack(client.download(`${this.#path}/archive`, { path: source }), staging);
      const items = await fs.readdir(staging);
      if (items.length !== 1) throw new SandboxError(`The sandbox's archive of ${source} wasn't one item. Nothing was copied.`);
      await merge(path.join(staging, items[0]!), target);
    } finally {
      await fs.rm(staging, { recursive: true, force: true });
    }
  }
}

/**
 * A throwaway Linux VM. Use `await using` or call delete when finished. Native sandboxes also end with the program
 * unless kept. Fleet and Daytona sandboxes stay until deleted or their time limits expire.
 */
export class Sandbox {
  readonly id: string;
  readonly files: Files;
  readonly #path: string;
  #hold: { close(): void } | undefined;

  private constructor(id: string) {
    this.id = id;
    this.#path = `/sandboxes/${encodeURIComponent(id)}`;
    this.files = new Files(this.#path);
  }

  /** Makes a sandbox with a container image's files, such as node:22, and waits until it's ready. */
  static async create(image: string, options: CreateOptions = {}): Promise<Sandbox> {
    const { keep = false, timeout = 600, network = "off", ...rest } = options;
    const deadline = Date.now() + timeout * 1000;
    const usingFleet = fleetMode();
    let info = usingFleet ? await fleet.create(image, options)
      : await client.call<SandboxInfo>("POST", "/sandboxes", { body: { image, network, ...rest, hold: !keep } });
    const box = new Sandbox(info.id);
    try {
      if (!keep && !usingFleet) box.#hold = client.hold(`${box.#path}/hold`);
      while (info.state === "creating") {
        const left = deadline - Date.now();
        if (left <= 0) throw new SandboxError(`The sandbox wasn't ready after ${timeout} seconds.`);
        info = usingFleet ? await fleet.get(box.#path, Math.ceil(Math.min(35000, left)))
          : await client.call("GET", box.#path, { wait: Math.max(1, Math.min(WAIT, Math.floor(left / 1000))), again: true });
      }
      if (info.state !== "ready") throw new SandboxError(info.error ?? info.endReason ?? `The sandbox is ${info.state}.`);
    } catch (error) {
      await box.delete().catch(() => {});
      throw error;
    }
    return box;
  }

  /** A sandbox made elsewhere or with keep, by its id or name. It isn't tied to this program. */
  static async connect(sandbox: string): Promise<Sandbox> {
    if (fleetMode()) return new Sandbox(await fleet.connect(sandbox));
    return new Sandbox((await client.call<SandboxInfo>("GET", `/sandboxes/${encodeURIComponent(sandbox)}`, { again: true })).id);
  }

  /** Sandboxes visible to this client. */
  static list(): Promise<SandboxInfo[]> {
    if (fleetMode()) return fleet.list();
    return client.call("GET", "/sandboxes", { again: true });
  }

  info(): Promise<SandboxInfo> {
    if (fleetMode()) return fleet.get(this.#path);
    return client.call("GET", this.#path, { again: true });
  }

  /** Starts a command and answers at once. See exec for what it takes. */
  start(command: string | readonly string[], options: StartOptions = {}): Promise<Command> {
    return this.#start(command, options, 0);
  }

  async #start(command: string | readonly string[], options: StartOptions, wait: number): Promise<Command> {
    const words = typeof command === "string" ? ["sh", "-c", command] : [...command];
    if (fleetMode()) return new Command(this.#path, words, await fleet.FleetProcess.start(this.#path, words, options, wait));
    const { cwd, env, user, stdin, timeout = 600, outputLimit } = options;
    // The key lets a request whose answer was lost be sent again without running the command twice.
    const body = { command: words, cwd, env, user, stdin, timeoutSeconds: timeout, outputLimit, idempotencyKey: randomUUID() };
    return new Command(this.#path, words, await client.call("POST", `${this.#path}/exec`, { body, wait, again: true }));
  }

  /**
   * Runs a command to its end. An array is a program and its arguments; a string is a line for sh. What it leaves running ends
   * with it. It runs as the image's user in /workspace, unless user or cwd says otherwise.
   */
  async exec(command: string | readonly string[], options: ExecOptions = {}): Promise<Result> {
    const { check, onStdout, onStderr, signal, ...rest } = options;
    signal?.throwIfAborted();
    const started = await this.#start(command, rest, onStdout || onStderr || signal ? 0 : WAIT);
    const abort = () => void started.askToEnd().catch(() => {});
    if (signal?.aborted) abort();
    signal?.addEventListener("abort", abort, { once: true });
    let result: Result;
    try {
      result = await started.wait({ onStdout, onStderr });
    } catch (error) {
      abort();
      throw error;
    } finally {
      signal?.removeEventListener("abort", abort);
    }
    signal?.throwIfAborted();
    if (check && !result.ok) throw new CommandFailed(started.command, result);
    return result;
  }

  /** Ends the sandbox and deletes its files. Deleting one that's gone does nothing. */
  async delete(): Promise<void> {
    try {
      await client.call("DELETE", this.#path, { again: true });
    } catch (error) {
      if (!(error instanceof SandboxError && (error.status === 404 || error.status === 410))) throw error;
    } finally {
      this.#hold?.close();
    }
  }

  async [Symbol.asyncDispose](): Promise<void> {
    await this.delete();
  }
}
