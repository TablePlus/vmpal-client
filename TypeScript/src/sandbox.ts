import * as matrix from "./matrix.ts";
import { randomUUID } from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";
import { CHUNK, Client, SandboxError, type SandboxClientOptions, transferOptions, type TransferOptions, type Write } from "./client.ts";
import { Computer } from "./computer.ts";
import { desktopAction, type DesktopStatus } from "./linux-desktop.ts";
import * as fleet from "./fleet.ts";
import { ExtendedFiles } from "./fs.ts";
import { Git } from "./git.ts";
import { getMetrics, Ports, type SystemMetrics } from "./preview.ts";
import { Processes, Terminals } from "./process.ts";
import * as policy from "./policy.ts";
import * as browser from "./browser.ts";
import * as discovery from "./discovery.ts";
import * as codeAPI from "./code.ts";
import * as lifecycle from "./lifecycle.ts";
import * as builds from "./build.ts";
import type { Image, LifecycleOptions, LifecyclePolicy, Volume, VolumeMount } from "./lifecycle.ts";
import { merge, pack, unpack } from "./tar.ts";

// Under the 30 to 100 s that proxies and MCP clients give an answer.
const WAIT = 25;

interface GatewayOptions {
  /** Stable across retries. Use 1–512 visible ASCII characters for keyed images, a UUID for VM clones. */
  idempotencyKey?: string;
  /** Seconds to retry after a capacity refusal, within timeout. Settings or Fleet only. Defaults to 0. */
  capacityRetry?: number;
  /** Cancel startup. An accepted sandbox with a known ID is cleaned up. */
  signal?: AbortSignal;
  /** Set false to return once accepted. Call box.wait() before use. */
  wait?: boolean;
  /** Limit HTTP(S) to these domains using a local or Fleet client key. */
  allowDomains?: readonly string[];
  /** Host variable names for the HTTPS gateway. Requires allowDomains. */
  secrets?: readonly string[];
}

export interface CreateOptions extends GatewayOptions, LifecyclePolicy {
  /** Keep the disk across stop and boot. Requires a Settings or Fleet key. */
  persistent?: boolean;
  /** One disk volume at /mnt/<name>. Local Settings key only. */
  volumes?: readonly VolumeMount[];
  env?: Record<string, string>;
  labels?: Record<string, string>;
  user?: string;
  /** "off" (none at all) or "internet" (public addresses only, never this computer or its network). */
  network?: "off" | "internet";
  name?: string;
  cpus?: number;
  memoryMB?: number;
  diskGB?: number;
  /** linux/arm64 or linux/amd64. */
  platform?: string;
  /** Keep a native sandbox after this program exits. Keyed sandboxes always use their time limits. */
  keep?: boolean;
  /** Seconds to wait for it. An image's first use downloads it. */
  timeout?: number;
}

export interface CloneOptions extends GatewayOptions {
  /** Folder containing the source VM on the host. */
  sourceLocation?: string;
  /** Destination folder on the host. */
  location?: string;
  /** Fleet computer to run on. */
  computer?: string;
  /** Seconds to wait for startup. Defaults to 600. */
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
  class?: string;
  created?: string;
  created_at?: string;
  name?: string;
  image: string;
  state: "creating" | "ready" | "pausing" | "paused" | "stopping" | "stopped" | "failed" | "deleted";
  persistent?: boolean;
  wakeOnRequest?: boolean;
  onTimeout?: string;
  onIdleTimeout?: string;
  labels?: Record<string, string>;
  /** Configured username on keyed endpoints, numeric guest identity on the native engine. */
  user?: string | { uid: number; gid: number };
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
  readonly #client: Client;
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
  constructor(sandbox: string, command: string[], answer: Answer | fleet.FleetProcess, client = new Client()) {
    this.#client = client;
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
    if (!this.#result) this.#take(await this.#client.call("GET", this.#path, { query: this.#offsets, again: true }));
    return !this.#result;
  }

  /** Its output as it comes: ["stdout", text] or ["stderr", text], until it ends. */
  async *output(): AsyncGenerator<["stdout" | "stderr", string]> {
    for (;;) {
      for (let next = this.#new.shift(); next; next = this.#new.shift()) yield next;
      if (this.#result) return;
      if (this.#fleet) this.#take(await this.#fleet.read());
      else this.#take(await this.#client.call("GET", this.#path, { query: this.#offsets, wait: WAIT, again: true }));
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
    await this.#client.call("POST", `${this.#path}/cancel`, { again: true });
  }
}

/** A sandbox's files. Its paths are absolute, or relative to /workspace. */
export class Files extends ExtendedFiles {
  readonly #client: Client;
  readonly #path: string;
  readonly #toolbox: boolean;

  /** @internal */
  constructor(sandbox: string, toolbox?: boolean, client = new Client()) {
    super(client, sandbox, toolbox ?? client.keyed);
    this.#client = client;
    this.#path = sandbox;
    this.#toolbox = toolbox ?? this.#client.keyed;
  }

  async read(path: string): Promise<Buffer> {
    const parts: Buffer[] = [];
    const content = this.#toolbox ? fleet.read(this.#client, this.#path, path) : this.#client.download(`${this.#path}/file`, { path });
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
    if (this.#toolbox) return fleet.write(this.#client, this.#path, path, send);
    await this.#client.upload(`${this.#path}/file`, { path }, send);
  }

  /**
   * Copies in from this computer: a folder's contents into a folder, or a file as destination (or into it, when it ends with
   * /). Links stay links.
   */
  async upload(source: string, destination = "/workspace", options: TransferOptions = {}): Promise<void> {
    const transfer = transferOptions(options);
    const item = await fs.realpath(source);
    let folder = destination;
    let name = "";
    if (!(await fs.stat(item)).isDirectory()) {
      const target = path.posix.resolve("/workspace", destination);
      const into = destination.endsWith("/") || destination === "/workspace";
      folder = into ? target : path.posix.dirname(target);
      name = into ? path.basename(path.resolve(source)) : path.posix.basename(target);
      if (!name) throw new TypeError("destination names a file, or a folder with / at its end.");
    }
    if (this.#toolbox) return fleet.upload(this.#client, this.#path, item, folder, name, transfer);
    await this.#client.upload(`${this.#path}/archive`, { path: folder }, (write) => pack(item, name, write), false, transfer);
  }

  /**
   * Copies out to this computer: a folder's contents into a folder, a file as a file. Files of the same names are replaced, and
   * nothing else is removed. Links stay links.
   */
  async download(source: string, destination: string, options: TransferOptions = {}): Promise<void> {
    const transfer = transferOptions(options);
    const target = path.resolve(destination);
    const parent = path.dirname(target);
    await fs.mkdir(parent, { recursive: true });
    // Beside the destination, so the last step is a move on the same drive.
    const staging = await fs.mkdtemp(path.join(parent, ".vmpal-copy-"));
    try {
      if (this.#toolbox) await fleet.download(this.#client, this.#path, source, staging, transfer);
      else await unpack(this.#client.download(`${this.#path}/archive`, { path: source }, transfer), staging);
      const items = await fs.readdir(staging);
      if (items.length !== 1) throw new SandboxError(`The sandbox's archive of ${source} wasn't one item. Nothing was copied.`);
      await merge(path.join(staging, items[0]!), target, transfer.signal);
    } finally {
      await fs.rm(staging, { recursive: true, force: true });
    }
  }
}

interface Startup {
  deadline: number;
  timeout: number;
  keep: boolean;
  usingFleet: boolean;
  wait: boolean;
  signal?: AbortSignal;
  logs?: string;
}

let connectHandle: (client: Client, id: string) => Sandbox;
let readyHandle: (client: Client, info: SandboxInfo, startup: Startup) => Promise<Sandbox>;

// Static calls resolve the environment at invocation. Explicit clients retain
// their own connection, discovery state and local build history.
class SandboxOperations {
  readonly #pinned?: Client;
  readonly #history: builds.BuildResult[] = [];

  constructor(client?: Client) { this.#pinned = client; }

  get #client(): Client { return this.#pinned ?? new Client(); }

  async currentApiKey() { return policy.currentApiKey(this.#client); }
  async listProjectSecrets() { return policy.listProjectSecrets(this.#client); }
  async getProjectSecret(name: string) { return policy.getProjectSecret(this.#client, name); }
  async setProjectSecret(name: string, value: string, options: policy.ProjectSecretOptions) {
    return policy.setProjectSecret(this.#client, name, value, options);
  }
  async deleteProjectSecret(name: string) { return policy.deleteProjectSecret(this.#client, name); }

  async search(options?: discovery.SearchOptions) { return discovery.search(this.#client, options); }
  searchAll(options?: discovery.SearchOptions) { return discovery.searchAll(this.#client, options); }
  async findByName(name: string, options?: { signal?: AbortSignal }) {
    return discovery.findByName(this.#client, name, options);
  }
  async batchWait(ids: readonly string[], options?: discovery.WaitOptions) {
    return discovery.batchWait(this.#client, ids, options);
  }

  /** Test fresh sandbox copies in parallel. Results and errors stay in target order. */
  runMatrix(command: readonly string[], targets: readonly matrix.MatrixTarget[], options: matrix.MatrixOptions = {}) {
    return matrix.runMatrix(new SandboxOperations(this.#client), command, targets, options);
  }

  /** Build an image locally or with fleetName using only the supplied files. */
  async buildImage(dockerfile: string, options?: builds.BuildOptions): Promise<builds.BuildResult> {
    return builds.build(this.#client, this.#history, dockerfile, options);
  }

  /** The last 20 completed builds on this client, newest first. */
  listBuilds(imageID?: string) { return builds.listBuilds(this.#history, imageID); }
  clearBuilds(): void { this.#history.length = 0; }

  /** Build locally or with fleetName and start the exact resulting image on the same client. */
  async createFromBuild(dockerfile: string, build: builds.BuildOptions = {}, options: CreateOptions = {}): Promise<Sandbox> {
    const client = this.#client;
    const { signal, ...fields } = options;
    signal?.throwIfAborted();
    if (build.platform !== undefined && fields.platform !== undefined && build.platform !== fields.platform) {
      throw new SandboxError("Build and sandbox platforms must match.");
    }
    const platform = build.platform ?? fields.platform;
    if (platform !== undefined && platform !== "linux/arm64" && platform !== "linux/amd64") {
      throw new SandboxError("Use linux/arm64 or linux/amd64 for the build platform.");
    }
    // A log callback can mutate the caller's environment and nested option objects.
    const startup = { ...structuredClone(fields), signal, platform };
    lifecycle.checkCreate(client, startup);
    const result = await builds.build(client, this.#history, dockerfile, { ...build, platform }, signal);
    return this.#create(client, result.imageID, startup, result.logs);
  }

  /** Makes a sandbox with a container image's files, such as node:22, and waits until it's ready. */
  async create(image: string, options: CreateOptions = {}): Promise<Sandbox> {
    return this.#create(this.#client, image, options);
  }

  async #create(client: Client, image: string, options: CreateOptions, logs?: string): Promise<Sandbox> {
    const { keep = false, timeout = 600, network = "off", allowDomains, secrets, signal, wait = true, capacityRetry = 0, ...rest } = options;
    signal?.throwIfAborted();
    lifecycle.checkCreate(client, options);
    const policy = fleet.policy(client, allowDomains, secrets, network);
    const deadline = Date.now() + timeout * 1000;
    const usingFleet = client.keyed;
    if (!usingFleet && capacityRetry !== 0) throw new SandboxError("capacityRetry requires a Settings or Fleet key.");
    const info = usingFleet ? await fleet.create(client, image, options, policy, deadline)
      : await client.call<SandboxInfo>("POST", "/sandboxes", { body: { ...rest, image, network, hold: !keep }, signal });
    return readyHandle(client, info, { deadline, timeout, keep, usingFleet, wait, signal, logs });
  }

  /**
   * Clone a VM by name, ID or absolute .vmpal path on the host. Set VMPAL_V1_API_URL and
   * VMPAL_API_KEY together for a local client or Fleet. Clones start offline by default.
   * With a client key, allowDomains and secrets enable the gateway for commands. Delete the clone when finished.
   */
  // Shut down the source on Windows. Only Mac hosts allow network access for clones.
  async createFromVM(vm: string, options: CloneOptions = {}): Promise<Sandbox> {
    if (typeof vm !== "string" || !vm.trim()) throw new SandboxError("Specify a VM name, ID or .vmpal path.");
    const supported = ["sourceLocation", "location", "computer", "timeout", "allowDomains", "secrets", "wait", "capacityRetry", "signal", "idempotencyKey"];
    if (!options || typeof options !== "object" || Array.isArray(options) || Object.keys(options).some(k => !supported.includes(k))) {
      throw new SandboxError("VM clone options are " + supported.join(", ") + ".");
    }
    const client = this.#client;
    const { sourceLocation, location, computer, timeout = 600, idempotencyKey = randomUUID() } = options;
    if (typeof idempotencyKey !== "string" || !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(idempotencyKey)) {
      throw new SandboxError("Use a UUID for VM clone idempotencyKey.");
    }
    if (!Number.isFinite(timeout) || timeout <= 0) throw new SandboxError("timeout must be positive.");
    const deadline = Date.now() + timeout * 1000;
    const body = { vm, sourceLocation, location, computer, idempotency_key: idempotencyKey,
      ...fleet.policy(client, options.allowDomains, options.secrets) };
    const info = await client.submitCreate<SandboxInfo>("/sandboxes/from-vm", body, deadline, options.capacityRetry, options.signal);
    return readyHandle(client, info, {
      deadline, timeout, keep: true, usingFleet: false, wait: options.wait ?? true, signal: options.signal,
    });
  }

  /** A sandbox made elsewhere or with keep, by its id or name. It isn't tied to this program. */
  async connect(sandbox: string): Promise<Sandbox> {
    const client = this.#client;
    if (client.keyed) return connectHandle(client, await fleet.connect(client, sandbox));
    return connectHandle(client, (await client.call<SandboxInfo>("GET", `/sandboxes/${encodeURIComponent(sandbox)}`, { again: true })).id);
  }

  /** Sandboxes visible to this client. */
  async list(): Promise<SandboxInfo[]> {
    const client = this.#client;
    if (client.keyed) return fleet.list(client);
    return client.call("GET", "/sandboxes", { again: true });
  }

  async listImages(): Promise<Image[]> {
    return lifecycle.list(this.#client, "images", lifecycle.image);
  }
  async getImage(idOrName: string): Promise<Image> {
    return lifecycle.lookup(this.#client, "images", idOrName, lifecycle.image);
  }
  async deleteImage(idOrName: string): Promise<void> {
    return lifecycle.remove(this.#client, "images", idOrName);
  }
  async createVolume(name: string, sizeGiB?: number): Promise<Volume> {
    return lifecycle.createVolume(this.#client, name, sizeGiB);
  }
  async listVolumes(): Promise<Volume[]> {
    return lifecycle.list(this.#client, "volumes", lifecycle.volume);
  }
  async getVolume(idOrName: string): Promise<Volume> {
    return lifecycle.lookup(this.#client, "volumes", idOrName, lifecycle.volume);
  }
  /** Permanently delete an unattached disk. */
  async deleteVolume(idOrName: string): Promise<void> {
    return lifecycle.remove(this.#client, "volumes", idOrName);
  }
}

/** A client bound to a Settings or Fleet endpoint, or a local discovery socket.
 * Omitting options snapshots the current environment. */
export class SandboxClient extends SandboxOperations {
  constructor(options?: SandboxClientOptions) { super(new Client(options)); }
}

const defaults = new SandboxOperations();

/**
 * A disposable sandbox. Use `await using` or call delete when finished. VM clones and Fleet sandboxes stay
 * until deleted or their time limits expire.
 */
export class Sandbox {
  static create = defaults.create.bind(defaults);
  static runMatrix = defaults.runMatrix.bind(defaults);
  static createFromVM = defaults.createFromVM.bind(defaults);
  static createFromBuild = defaults.createFromBuild.bind(defaults);
  static connect = defaults.connect.bind(defaults);
  static list = defaults.list.bind(defaults);
  static search = defaults.search.bind(defaults);
  static searchAll = defaults.searchAll.bind(defaults);
  static findByName = defaults.findByName.bind(defaults);
  static batchWait = defaults.batchWait.bind(defaults);
  static buildImage = defaults.buildImage.bind(defaults);
  static listBuilds = defaults.listBuilds.bind(defaults);
  static clearBuilds = defaults.clearBuilds.bind(defaults);
  static listImages = defaults.listImages.bind(defaults);
  static getImage = defaults.getImage.bind(defaults);
  static deleteImage = defaults.deleteImage.bind(defaults);
  static createVolume = defaults.createVolume.bind(defaults);
  static listVolumes = defaults.listVolumes.bind(defaults);
  static getVolume = defaults.getVolume.bind(defaults);
  static deleteVolume = defaults.deleteVolume.bind(defaults);
  static currentApiKey = defaults.currentApiKey.bind(defaults);
  static listProjectSecrets = defaults.listProjectSecrets.bind(defaults);
  static getProjectSecret = defaults.getProjectSecret.bind(defaults);
  static setProjectSecret = defaults.setProjectSecret.bind(defaults);
  static deleteProjectSecret = defaults.deleteProjectSecret.bind(defaults);

  readonly #client: Client;
  readonly id: string;
  readonly files: Files;
  readonly computer: Computer;
  readonly git: Git;
  readonly ports: Ports;
  readonly process: Processes;
  readonly pty: Terminals;

  readonly #path: string;
  readonly #toolbox: boolean;
  #hold: { close(): void } | undefined;
  #buildLogs = "";

  private constructor(client: Client, id: string, toolbox = client.keyed) {
    this.#client = client;
    this.id = fleet.validID(id);
    // Reconnected VM clones use native command and file routes even behind a client key.
    this.#toolbox = toolbox && !id.startsWith("vm_");
    this.#path = `/sandboxes/${encodeURIComponent(id)}`;
    this.files = new Files(this.#path, this.#toolbox, client);
    this.computer = new Computer(this.id, client);
    this.git = new Git(client, this.#path, this.#toolbox);
    this.ports = new Ports(client, this.#path, this.#toolbox);
    this.process = new Processes(client, this.#path, this.#toolbox);
    this.pty = new Terminals(client, this.#path, this.#toolbox);
  }

  /** Set environment overrides for future processes. Unsetting a name restores its image default. */
  async updateEnv(env: Record<string, string> = {}, options: { unset?: readonly string[] } = {}): Promise<void> {
    if (!this.#toolbox) throw new SandboxError("Updating the environment requires a Linux image with a Settings or Fleet key.");
    if (!env || typeof env !== "object" || Array.isArray(env) || !options || typeof options !== "object" ||
        Array.isArray(options) || Object.keys(options).some(key => key !== "unset")) {
      throw new SandboxError("Provide a variable map and an optional unset list.");
    }
    const entries = Object.entries(env);
    const { unset = [] } = options;
    if (!Array.isArray(unset) || !(entries.length || unset.length)) {
      throw new SandboxError("Set or unset at least one environment variable.");
    }
    const validateName = (name: string) => {
      if (typeof name !== "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(name) || name.startsWith("VMPAL_")) {
        throw new SandboxError("Use portable environment names without the VMPAL_ prefix.");
      }
    };
    let total = 0;
    for (const [name, value] of entries) {
      validateName(name);
      if (typeof value !== "string" || value.includes("\0") || Buffer.from(value).toString() !== value) {
        throw new SandboxError("Environment values must be strings without NUL bytes.");
      }
      const bytes = name.length + Buffer.byteLength(value) + 1;
      total += bytes;
      if (bytes > 128 * 1024 || total > 1024 * 1024) throw new SandboxError("Environment exceeds 128 KiB per variable or 1 MiB total.");
    }
    const variables = Object.fromEntries(entries);
    const remove = Array.from(unset);
    for (const name of remove) {
      validateName(name);
      if (Object.hasOwn(variables, name)) throw new SandboxError("Cannot set and unset the same variable.");
    }
    await this.#client.call("POST", fleet.toolbox(this.#path) + "/env", { body: { env: variables, unset: remove } });
  }

  /** Sample the guest's current CPU, memory and disk usage. */
  metrics(): Promise<SystemMetrics> {
    return getMetrics(this.#client, this.#path, this.#toolbox);
  }

  /** Run code with structured interpreter output. The runtime must be in the image. */
  runCode(code: string, options?: codeAPI.CodeOptions): Promise<codeAPI.CodeResult> {
    return codeAPI.runCode(this.#client, this.#path, this.#toolbox, code, options);
  }

  createCodeSession(options?: codeAPI.CodeSessionOptions): Promise<codeAPI.CodeSession> {
    return codeAPI.createCodeSession(this.#client, this.#path, this.#toolbox, options);
  }

  listCodeSessions(): Promise<codeAPI.CodeSession[]> {
    return codeAPI.listCodeSessions(this.#client, this.#path, this.#toolbox);
  }

  deleteCodeSession(id: string): Promise<void> {
    return codeAPI.deleteCodeSession(this.#client, this.#path, this.#toolbox, id);
  }

  createAccessToken(options?: policy.AccessTokenOptions): Promise<policy.AccessToken> {
    return policy.createAccessToken(this.#client, this.#path, this.#toolbox, options);
  }

  /** Issue a scoped Streamable HTTP MCP token for a Linux image or VM clone. */
  mcpEndpoint(options?: policy.MCPEndpointOptions): Promise<policy.MCPEndpoint> {
    return policy.mcpEndpoint(this.#client, this.#path, this.#toolbox, options);
  }

  /** Start or reuse an X display. The image needs Xvfb, xdotool and scrot. */
  startDesktop(): Promise<DesktopStatus> {
    return desktopAction(this.#client, this.#path, "startDesktop");
  }

  /** Inspect the Linux display without launching it. */
  desktopStatus(): Promise<DesktopStatus> {
    return desktopAction(this.#client, this.#path, "desktopStatus");
  }

  /** Stop the Linux display and disconnect its graphical applications. */
  stopDesktop(): Promise<DesktopStatus> {
    return desktopAction(this.#client, this.#path, "stopDesktop");
  }

  /** Create a private browser link to this desktop. Defaults to view only for ten minutes. */
  liveView(options?: policy.LiveViewOptions): Promise<policy.LiveView> {
    return policy.liveView(this.#client, this.#path, this.#toolbox, options);
  }

  /** Issue a private single-use link. Opening it starts a Linux shell. */
  webTerminal(options?: browser.WebTerminalOptions): Promise<policy.LiveView> {
    return browser.webTerminal(this.#client, this.#path, this.#toolbox, options);
  }

  /** Wait for a human to take control of this desktop and explicitly return it. */
  requestHandoff(options: browser.HandoffOptions): Promise<void> {
    return browser.requestHandoff(this.#client, this.#path, options);
  }

  rotateSigningKey(): Promise<void> {
    return policy.rotateSigningKey(this.#client, this.#path, this.#toolbox);
  }

  getNetworkPolicy(): Promise<policy.NetworkPolicyState> {
    return policy.getNetworkPolicy(this.#client, this.#path, this.#toolbox);
  }

  updateNetworkPolicy(spec: policy.NetworkPolicy, options: policy.RevisionOptions): Promise<policy.NetworkPolicyState> {
    return policy.updateNetworkPolicy(this.#client, this.#path, this.#toolbox, spec, options);
  }

  resetNetworkPolicy(options: policy.RevisionOptions): Promise<policy.NetworkPolicyState> {
    return policy.resetNetworkPolicy(this.#client, this.#path, this.#toolbox, options);
  }

  getSecrets(): Promise<policy.SecretBindings> {
    return policy.getSecrets(this.#client, this.#path, this.#toolbox);
  }

  replaceSecrets(names: readonly (string | policy.SecretBinding)[], options: policy.RevisionOptions): Promise<policy.SecretBindings> {
    return policy.replaceSecrets(this.#client, this.#path, this.#toolbox, names, options);
  }

  /** Output from createFromBuild on this handle, or an empty string for other sandboxes. */
  buildLogs(): string { return this.#buildLogs; }

  /** Wait for a state without deleting the sandbox on timeout or cancellation. */
  wait(options?: discovery.WaitOptions): Promise<SandboxInfo> {
    return discovery.wait(this.#client, this.#path, this.id, options);
  }

  // Factories are shared with SandboxClient while the handle constructor remains private.
  static {
    connectHandle = (client, id) => new Sandbox(client, id);
    readyHandle = Sandbox.#ready;
  }

  static async #ready(client: Client, info: SandboxInfo, startup: Startup): Promise<Sandbox> {
    const { deadline, timeout, keep, usingFleet, wait, signal, logs = "" } = startup;
    const box = new Sandbox(client, info.id, usingFleet);
    box.#buildLogs = logs;
    try {
      signal?.throwIfAborted();
      if (!keep && !usingFleet) box.#hold = client.hold(`${box.#path}/hold`);
      if (!wait && info.state === "creating") return box;
      while (info.state === "creating") {
        const left = deadline - Date.now();
        if (left <= 0) throw new SandboxError(`The sandbox wasn't ready after ${timeout} seconds.`);
        info = usingFleet ? await fleet.get(client, box.#path, Math.ceil(Math.min(35000, left)), signal)
          : await client.call("GET", box.#path, { wait: Math.max(1, Math.min(WAIT, Math.floor(left / 1000))), again: true, signal });
        if (box.id !== info.id) throw new SandboxError("VMPal returned a different sandbox ID.");
        signal?.throwIfAborted();
      }
      if (info.state !== "ready") throw new SandboxError(info.error ?? info.endReason ?? `The sandbox is ${info.state}.`);
    } catch (error) {
      return box.#cleanup(error);
    }
    return box;
  }

  info(): Promise<SandboxInfo> {
    if (this.#toolbox) return fleet.get(this.#client, this.#path);
    return this.#client.call("GET", this.#path, { again: true });
  }

  async #cleanup(error: unknown): Promise<never> {
    try {
      await this.delete();
    } catch (cleanupError) {
      throw new AggregateError([error, cleanupError], "Startup failed and VMPal could not delete sandbox " + this.id + ".");
    }
    throw error;
  }

  #linux(): Client {
    if (!this.#toolbox) throw new SandboxError("Lifecycle requires a Linux image with a Settings or Fleet key, not a VM clone or native connection.");
    return this.#client;
  }

  /** Shut down a persistent sandbox, keeping its disk. */
  async stop(options: LifecycleOptions = {}): Promise<void> {
    await lifecycle.transition(this.#linux(), this.#path, this.id, "stop", options);
  }

  /** Start a stopped sandbox and wait for readiness. Use start to run a command. */
  async boot(options: LifecycleOptions = {}): Promise<void> {
    await lifecycle.transition(this.#linux(), this.#path, this.id, "start", options);
  }

  async restart(options: LifecycleOptions = {}): Promise<void> {
    await lifecycle.transition(this.#linux(), this.#path, this.id, "restart", options);
  }

  async pause(options: LifecycleOptions = {}): Promise<void> {
    await lifecycle.transition(this.#linux(), this.#path, this.id, "pause", options);
  }

  async resume(options: LifecycleOptions = {}): Promise<void> {
    await lifecycle.transition(this.#linux(), this.#path, this.id, "resume", options);
  }

  /** Change just the supplied time limits, expiry actions or wake behavior. */
  async setLifecycle(policy: LifecyclePolicy): Promise<void> {
    await this.#linux().call("PATCH", this.#path + "/lifecycle-policy", { body: lifecycle.policy(policy) });
  }

  async resetIdleTimer(): Promise<void> {
    await this.#linux().call("POST", this.#path + "/reset-idle-timer", { body: {} });
  }

  /** Replace all labels. Use {} to clear them. */
  async setLabels(labels: Record<string, string>): Promise<void> {
    if (!labels || typeof labels !== "object" || Array.isArray(labels)) throw new SandboxError("Use an object for labels.");
    await this.#linux().call("PUT", this.#path + "/labels", { body: { labels } });
  }

  /** Copy a persistent disk without memory. A stopped or paused source yields a stopped child. */
  async fork(name?: string, options: LifecycleOptions = {}): Promise<Sandbox> {
    const until = lifecycle.deadline(options);
    const reply = await lifecycle.fork(this.#linux(), this.#path, this.id, name, until, options.signal);
    const child = new Sandbox(this.#client, reply.id);
    try {
      options.signal?.throwIfAborted();
      if (reply.status !== "stopped" && reply.status !== "running") {
        await lifecycle.waitFor(this.#client, child.#path, child.id, "ready", until, options.signal);
      }
      return child;
    } catch (error) {
      return child.#cleanup(error);
    }
  }

  /** Save the disk on its host. Pass image.id to Sandbox.create to make independent copies. */
  async captureImage(name: string): Promise<Image> {
    return lifecycle.capture(this.#linux(), this.#path, name);
  }

  /** Starts a command and answers at once. See exec for what it takes. */
  start(command: string | readonly string[], options: StartOptions = {}): Promise<Command> {
    return this.#start(command, options, 0);
  }

  async #start(command: string | readonly string[], options: StartOptions, wait: number): Promise<Command> {
    const words = typeof command === "string" ? ["sh", "-c", command] : [...command];
    if (this.#toolbox) {
      const process = await fleet.FleetProcess.start(this.#client, this.#path, words, options, wait);
      return new Command(this.#path, words, process, this.#client);
    }
    const { cwd, env, user, stdin, timeout = 600, outputLimit } = options;
    // The key lets a request whose answer was lost be sent again without running the command twice.
    const body = { command: words, cwd, env, user, stdin, timeoutSeconds: timeout, outputLimit, idempotencyKey: randomUUID() };
    const answer = await this.#client.call<Answer>("POST", `${this.#path}/exec`, { body, wait, again: true });
    return new Command(this.#path, words, answer, this.#client);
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

  /** Wait up to 60 seconds for a keyed sandbox to release its disk. Deleting one that's gone does nothing. */
  async delete(): Promise<void> {
    const until = lifecycle.deadline({ timeout: 60 });
    const signal = this.#client.keyed ? AbortSignal.timeout(60_000) : undefined;
    try {
      let accepted = false;
      const reply = await this.#client.call<{ id?: string; status?: string }>("DELETE", this.#path, {
        again: true, signal, onStatus: status => { accepted = status === 202; },
      });
      if (reply?.id !== undefined && reply.id !== this.id) throw new SandboxError("VMPal returned a different sandbox ID.");
      if (this.#client.keyed && (accepted || reply?.status === "deleting")) {
        await lifecycle.waitFor(this.#client, this.#path, this.id, "deleted", until, signal);
      }
    } catch (error) {
      if (signal?.aborted) throw new SandboxError("Timed out waiting for sandbox deletion.");
      if (!(error instanceof SandboxError && (error.status === 404 || error.status === 410))) throw error;
    } finally {
      this.#hold?.close();
    }
  }

  async [Symbol.asyncDispose](): Promise<void> {
    await this.delete();
  }
}
