import type { IncomingMessage } from "node:http";
import https from "node:https";
import { setTimeout as delay } from "node:timers/promises";

type Fields = Record<string, unknown>;
type Call = (name: string, args: Fields, signal?: AbortSignal) => Promise<Fields>;
const hostID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;

export class FleetError extends Error {
  readonly status: number;

  constructor(message: string, status = 0) {
    super(message);
    this.name = "FleetError";
    this.status = status;
  }
}

export interface FleetAuditActionGroup {
  targetType: string;
  /** Full action names for listAuditLogs. */
  actions: string[];
}

export interface FleetAuditActionList {
  targets: FleetAuditActionGroup[];
}

export interface FleetAuditOptions {
  /** Match this exact action, e.g. agent.tool. */
  action?: string;
  /** nextBefore from the previous page with the same filter. */
  before?: string;
  signal?: AbortSignal;
}

export interface FleetAuditEvent {
  id: string;
  /** RFC 3339 timestamp. */
  at: string;
  actorKind: string;
  actor: string;
  action: string;
  /** Fleet UUID, or empty if no computer is visible for this event. */
  hostId: string;
  host: string;
  tool: string;
  /** answered, failed or unanswered for known agent tools, otherwise empty. */
  outcome: string;
}

export interface FleetAuditPage {
  /** Up to 50 activity summaries, newest first. */
  events: FleetAuditEvent[];
  /** Empty at the end of the matching history. */
  nextBefore: string;
}

const auditAction = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/;

function auditID(value: unknown): value is string {
  return typeof value === "string" && /^[1-9][0-9]{0,18}$/.test(value) && BigInt(value) <= 9223372036854775807n;
}

export interface FleetComputerOptions {
  /** Require this exact Fleet computer ID, even when several computers share a name. */
  fleetUUID: string;
}

export interface FleetExecOptions {
  cwd?: string;
  env?: Record<string, string>;
  /** Host timeout, in seconds. Defaults to 30. */
  timeoutSeconds?: number;
  /** Throw FleetCommandFailed for unsuccessful commands. */
  check?: boolean;
  /** Stop waiting. The command may keep running on the host. */
  signal?: AbortSignal;
}

export interface FleetStatus extends Fields {
  kind: "computer";
  executionAvailable: boolean;
}

/** Long output may contain only the tail of each stream. Check truncated. */
export interface FleetResult {
  state: "completed" | "failed";
  jobId: string;
  exitCode: number | null;
  stdout: string;
  stderr: string;
  user: string;
  elevated: boolean | null;
  truncated: boolean;
  timedOut: boolean;
  cancelled: boolean;
  error: string;
  ok: boolean;
}

export class FleetCommandFailed extends FleetError {
  readonly #result: FleetResult;

  constructor(result: FleetResult) {
    const reason = result.timedOut ? "timed out" : result.cancelled ? "was cancelled" : "failed";
    super(`Fleet command ${reason}${result.exitCode === null ? "" : " (exit status " + result.exitCode + ")"}.`);
    this.name = "FleetCommandFailed";
    this.#result = result;
  }

  get result(): FleetResult { return this.#result; }
}

function object(value: unknown): value is Fields {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function invalid(): never { throw new FleetError("Invalid Fleet response."); }

function parse(text: string): Fields {
  let data: unknown;
  try { data = JSON.parse(text); } catch { invalid(); }
  if (!object(data)) invalid();
  return data;
}

// Direct, single-use HTTPS. Never redirect or retry a command after a lost answer.
async function post(token: string, body: string, signal?: AbortSignal): Promise<string> {
  const deadline = AbortSignal.timeout(90_000);
  try {
    const response = await new Promise<IncomingMessage>((resolve, reject) => {
      const req = https.request({
        hostname: "vmpal.com", path: "/v1/fleet/mcp", method: "POST", agent: false,
        signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
        headers: {
          Authorization: "Bearer " + token, "Content-Type": "application/json",
          Accept: "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18",
        },
      }, resolve);
      req.on("error", reject);
      req.end(body);
    });
    if (response.statusCode !== 200) {
      response.destroy();
      throw new FleetError(`Fleet returned HTTP ${response.statusCode}.`, response.statusCode);
    }
    const chunks: Buffer[] = [];
    let size = 0;
    for await (const chunk of response) {
      size += chunk.length;
      if (size > (8 << 20)) throw new FleetError("Fleet response exceeded 8 MiB.");
      chunks.push(chunk);
    }
    return Buffer.concat(chunks).toString();
  } catch (error) {
    if (error instanceof FleetError) throw error;
    if (signal?.aborted) throw new FleetError("Stopped waiting for Fleet.");
    if (deadline.aborted) throw new FleetError("Fleet did not respond in time.");
    throw new FleetError("Could not receive the Fleet response.");
  }
}

/** Use a personal API token from Account › AI Apps and API Tokens. */
export class FleetClient {
  readonly #call: Call;

  constructor(token: string) {
    if (typeof token !== "string" || !/^[!-~]+$/.test(token) || /^(vmpal_sk_|vmpal_sb_|vmpfr_)/i.test(token)) {
      throw new FleetError("Pass a personal Fleet API token from Account › AI Apps and API Tokens.");
    }
    this.#call = async (name, args, signal) => {
      if (signal?.aborted) throw new FleetError("Stopped waiting for Fleet.");
      const body = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: args } });
      const reply = parse(await post(token, body, signal));
      if (reply.jsonrpc !== "2.0" || reply.id !== 1) invalid();
      const failure = (message: unknown) => new FleetError(typeof message === "string" && message
        ? message.replaceAll(token, "[redacted]").slice(0, 1000) : `Fleet rejected ${name}.`);
      if ("error" in reply) throw failure(object(reply.error) && reply.error.message);
      const result = reply.result;
      if (!object(result) || ("isError" in result && typeof result.isError !== "boolean")) invalid();
      const content = result.content ?? [];
      if (!Array.isArray(content)) invalid();
      const text = content.find(part => part?.type === "text")?.text;
      if (result.isError) throw failure(text);
      if (object(result.structuredContent)) return result.structuredContent;
      if (result.structuredContent != null || typeof text !== "string") invalid();
      return parse(text);
    };
  }

  /** List supported filters, including actions with no recorded events. */
  async listAuditActions({ signal }: { signal?: AbortSignal } = {}): Promise<FleetAuditActionList> {
    const { targets: rows } = await this.#call("fleet_list_audit_actions", {}, signal);
    if (!Array.isArray(rows)) throw new FleetError("Expected a Fleet audit action catalog.");
    const seen = new Set<string>();
    const targets = rows.map(row => {
      if (!object(row)) invalid();
      const { targetType, actions } = row;
      if (typeof targetType !== "string" || !auditAction.test(targetType) || targetType.includes(".") ||
          seen.has(targetType) || !Array.isArray(actions) || !actions.length) invalid();
      seen.add(targetType);
      for (const name of actions) {
        if (typeof name !== "string" || !auditAction.test(name) || !name.startsWith(targetType + ".") ||
            name === targetType + "." || seen.has(name)) invalid();
        seen.add(name);
      }
      return { targetType, actions };
    });
    return { targets };
  }

  /** Read Fleet Activity for the token's organization. A read-only Fleet token is sufficient. */
  async listAuditLogs({ action = "", before = "", signal }: FleetAuditOptions = {}): Promise<FleetAuditPage> {
    const args: Fields = { summary: true };
    if (action !== "") {
      if (typeof action !== "string" || !auditAction.test(action)) throw new FleetError("Invalid Fleet audit action.");
      args.action = action;
    }
    if (before !== "") {
      if (!auditID(before)) throw new FleetError("Invalid Fleet audit cursor.");
      args.cursor = before;
    }
    const { summary, events: rows, nextBefore } = await this.#call("fleet_activity", args, signal);
    // Older servers may return a full activity page without filtering.
    if (summary !== true || typeof nextBefore !== "string" || !Array.isArray(rows) || rows.length > 50) {
      throw new FleetError("Expected a Fleet activity summary.");
    }
    const events: FleetAuditEvent[] = [];
    let previous = before;
    for (const row of rows) {
      if (!object(row)) invalid();
      const { id, at, actorKind, actor, action: name, hostId, host, tool, outcome } = row;
      if (!auditID(id) || (previous && BigInt(id) >= BigInt(previous)) ||
          typeof at !== "string" || !at || typeof actorKind !== "string" || !actorKind ||
          typeof actor !== "string" || typeof name !== "string" || !auditAction.test(name) ||
          (action && name !== action) || typeof hostId !== "string" || (hostId && !hostID.test(hostId)) ||
          typeof host !== "string" || typeof tool !== "string" || typeof outcome !== "string") invalid();
      previous = id;
      events.push({ id, at, actorKind, actor, action: name, hostId, host, tool, outcome });
    }
    if (nextBefore && (events.length !== 50 || nextBefore !== previous)) invalid();
    return { events, nextBefore };
  }

  async listComputers(): Promise<FleetComputer[]> {
    const { computers } = await this.#call("fleet_list_computers", {});
    if (!Array.isArray(computers)) invalid();
    return computers.map(item => new FleetComputer(item, this.#call));
  }

  /** A UUID always selects by ID. Other values must match one full name, ignoring case. */
  computer(nameOrID: string): Promise<FleetComputer>;
  computer(options: FleetComputerOptions): Promise<FleetComputer>;
  /** Select by UUID and require the supplied name or ID to match that computer. */
  computer(nameOrID: string, options: FleetComputerOptions): Promise<FleetComputer>;
  async computer(selector: string | FleetComputerOptions, options?: FleetComputerOptions): Promise<FleetComputer> {
    const key = typeof selector === "string" ? selector.trim().toLowerCase() : "";
    if (!key && (typeof selector === "string" || arguments.length > 1)) {
      throw new FleetError("Pass a computer name or ID.");
    }
    let id = hostID.test(key) ? key : "";
    // Explicitly passing undefined must never downgrade a pinned lookup to name-only.
    if (typeof selector !== "string" || arguments.length > 1) {
      const pin = typeof selector === "string" ? options : selector;
      const uuid = object(pin) && pin.fleetUUID;
      if (typeof uuid !== "string" || !hostID.test(uuid)) throw new FleetError("Pass a valid fleetUUID.");
      id = uuid.toLowerCase();
    }
    const hosts = await this.listComputers();
    const matches = hosts.filter(h => id ? h.id.toLowerCase() === id : h.name.toLowerCase() === key);
    if (!matches.length) throw new FleetError("No matching Fleet computer.");
    if (matches.length > 1) throw new FleetError("Ambiguous Fleet computer. Use its unique ID.");
    const host = matches[0]!;
    if (id && key && key !== (hostID.test(key) ? id : host.name.toLowerCase())) {
      throw new FleetError("The computer name or ID does not match fleetUUID.");
    }
    return host;
  }
}

/** A real Fleet computer. Commands run as the signed-in account. */
export class FleetComputer {
  readonly id: string;
  readonly name: string;
  readonly system: string;
  readonly model: string;
  readonly group: string;
  readonly online: boolean;
  readonly #call: Call;

  /** @internal */
  constructor(item: unknown, call: Call) {
    if (!object(item) || typeof item.id !== "string" || !hostID.test(item.id) ||
        typeof item.name !== "string" || !item.name.trim() || typeof item.system !== "string" ||
        !item.system.trim() || typeof item.online !== "boolean" ||
        (item.model !== undefined && typeof item.model !== "string") ||
        (item.group !== undefined && typeof item.group !== "string")) invalid();
    this.id = item.id;
    this.name = item.name;
    this.system = item.system;
    this.model = item.model ?? "";
    this.group = item.group ?? "";
    this.online = item.online;
    this.#call = (name, args, signal) => {
      if (!this.online) throw new FleetError("This Fleet computer is offline.");
      return call(name, { ...args, computer: this.id, vm: this.id }, signal);
    };
    Object.freeze(this);
  }

  async status(signal?: AbortSignal): Promise<FleetStatus> {
    const status = await this.#call("vmpal_status", {}, signal);
    if (status.kind !== "computer") throw new FleetError("Fleet did not return a host computer.");
    if (typeof status.executionAvailable !== "boolean") invalid();
    return status as FleetStatus;
  }

  /** Run an executable with literal arguments. No implicit shell or elevation. */
  async exec(argv: readonly string[], options: FleetExecOptions = {}): Promise<FleetResult> {
    const { cwd, env, timeoutSeconds, check, signal } = options;
    if (!Array.isArray(argv) || !argv.length || [...argv].some(arg => typeof arg !== "string" || arg.includes("\0")) || !argv[0].trim()) {
      throw new FleetError("Pass a nonempty argument list beginning with a program.");
    }
    if (cwd !== undefined && (typeof cwd !== "string" || !cwd || cwd.includes("\0"))) {
      throw new FleetError("Pass a nonempty working directory.");
    }
    if (env !== undefined && (!object(env) || Object.entries(env).some(([k, v]) =>
      !k || /[=\0]/.test(k) || typeof v !== "string" || v.includes("\0")))) {
      throw new FleetError("Pass environment variable names and string values.");
    }
    if (timeoutSeconds !== undefined && (!Number.isInteger(timeoutSeconds) || timeoutSeconds < 1 || timeoutSeconds > 86400)) {
      throw new FleetError("timeoutSeconds must be an integer from 1 to 86400.");
    }
    const args = { command: argv[0], args: argv.slice(1), cwd, env: env && { ...env }, timeoutSeconds, waitSeconds: 20 };
    if (!(await this.status(signal)).executionAvailable) throw new FleetError("Command execution is unavailable on this computer.");
    let start = performance.now();
    const deadline = start + ((timeoutSeconds ?? 30) + 60) * 1000;
    let data = await this.#call("vmpal_exec", args, signal);
    const job = data.jobId;
    if (job !== undefined && (typeof job !== "string" || !job.trim())) invalid();
    while (data.state === "running" || data.state === "cancelling") {
      if (!job || data.jobId !== job) invalid();
      if (performance.now() >= deadline) throw new FleetError("Stopped waiting. The command may still be running.");
      const ms = typeof data.pollAfterMs === "number" ? Math.max(100, Math.min(2000, data.pollAfterMs)) : 500;
      const remaining = start + ms - performance.now();
      if (remaining > 0) {
        try { await delay(remaining, undefined, { signal }); }
        catch { throw new FleetError("Stopped waiting for Fleet."); }
      }
      start = performance.now();
      data = await this.#call("vmpal_exec_result", { jobId: job, waitSeconds: 20 }, signal);
    }
    // Windows can omit jobId on the final answer.
    if (data.jobId !== undefined && data.jobId !== job) invalid();
    const result = commandResult(data, job ?? "");
    if (check && !result.ok) throw new FleetCommandFailed(result);
    return result;
  }
}

function commandResult(data: Fields, jobId: string): FleetResult {
  const { state, stdout = "", stderr = "", truncated = false, timedOut = false, cancelled = false } = data;
  const user = data.user ?? "", error = data.error ?? "", elevated = data.elevated ?? null, exitCode = data.exitCode ?? null;
  if ((state !== "completed" && state !== "failed") || (exitCode !== null && (typeof exitCode !== "number" || !Number.isInteger(exitCode))) ||
      typeof stdout !== "string" || typeof stderr !== "string" || typeof user !== "string" || typeof error !== "string" ||
      (elevated !== null && typeof elevated !== "boolean") || typeof truncated !== "boolean" ||
      typeof timedOut !== "boolean" || typeof cancelled !== "boolean") invalid();
  const ok = state === "completed" && exitCode === 0 && !error && !timedOut && !cancelled;
  return { state, jobId, exitCode, stdout, stderr, user, elevated, truncated, timedOut, cancelled, error, ok };
}
