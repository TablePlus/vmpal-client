import { SandboxError, type Client } from "./client.ts";
import { absolute, toolbox, validID } from "./fleet.ts";
import { logCursor, nextToolboxLogs, processTimeout, writeStdin } from "./process-io.ts";

export interface PTYOptions {
  /** Defaults to the image's interactive shell. */
  argv?: readonly string[];
  /** Terminal size in characters. Defaults to 80 columns by 24 rows. */
  cols?: number;
  rows?: number;
  cwd?: string;
  user?: string;
  env?: Record<string, string>;
  /** Seconds before termination. Zero (default) leaves the terminal running. */
  timeout?: number;
}

export interface PTYChunk {
  /** Raw terminal bytes, including escapes. The final chunk can contain data. */
  data: Uint8Array;
  eof: boolean;
  /** Earlier bytes were dropped while the reader was behind. */
  truncated: boolean;
}

export interface PTYExit {
  reason: string;
  exitCode: number | null;
  signal: string | null;
}

function dimensions(cols: number, rows: number) {
  if (![cols, rows].every(n => Number.isInteger(n) && n >= 1 && n <= 65535)) {
    throw new SandboxError("Terminal columns and rows must be between 1 and 65535.");
  }
  return { cols, rows };
}

/** Interactive terminal. Write and resize independently while a read or wait is pending. */
export class PTY {
  readonly id: string;
  readonly #client: Client;
  readonly #path: string;
  #reading = false;
  #cursor = "0";
  #eof = false;

  constructor(client: Client, path: string, id: string, cursor = "0") {
    this.#cursor = logCursor(cursor);
    this.id = validID(id);
    this.#client = client;
    this.#path = path + "/" + encodeURIComponent(this.id);
  }

  /** Wait for output or EOF. Aborting a read leaves the terminal running. */
  async read(signal?: AbortSignal): Promise<PTYChunk> {
    if (this.#reading) throw new SandboxError("A terminal read is already in progress.");
    if (this.#eof) return { data: Buffer.alloc(0), eof: true, truncated: false };
    this.#reading = true;
    try {
      const page = await nextToolboxLogs(this.#client, this.#path, this.#cursor, "base64", signal);
      const data = Buffer.concat(page.frames.map(frame => {
        if (frame.channel !== "pty") throw new SandboxError("Unexpected terminal log channel.");
        const part = Buffer.from(frame.data, "base64");
        if (part.toString("base64") !== frame.data) throw new SandboxError("Invalid terminal output encoding.");
        return part;
      }));
      this.#cursor = page.nextCursor;
      this.#eof = page.eof;
      return { data, eof: page.eof, truncated: !!page.truncatedHead };
    } finally {
      this.#reading = false;
    }
  }

  /** Send input exactly as supplied. Include a newline to submit a command. */
  async write(data: Uint8Array | string): Promise<void> {
    await writeStdin(this.#client, this.#path, data);
  }

  /** Pass to box.pty.connect() to resume after the last read. */
  get cursor(): string { return this.#cursor; }

  /** Stop the terminal and remove its record and logs. */
  async delete(): Promise<void> {
    await this.#client.call("DELETE", this.#path);
  }

  async resize(cols: number, rows: number): Promise<void> {
    await this.#client.call("POST", this.#path + "/resize", { body: dimensions(cols, rows) });
  }

  /** Wait for exit without consuming unread bytes. */
  async wait(): Promise<PTYExit> {
    for (;;) {
      const exit = await this.#client.call<PTYExit>("GET", this.#path + "/wait", { query: { timeoutMs: 25000 }, again: true });
      if (!exit.reason) throw new SandboxError("Missing terminal exit reason.");
      if (exit.reason !== "timed_out" || exit.exitCode != null || exit.signal) return exit;
      // Both a long poll and the process itself can time out.
      const status = await this.#client.call<PTYExit & { state: string }>("GET", this.#path, { again: true });
      if (status.state === "terminal") {
        return { reason: status.reason, exitCode: status.exitCode ?? null, signal: status.signal ?? null };
      }
    }
  }

  /** Stop the process, leaving its output available to read(). */
  async cancel(): Promise<void> {
    try {
      await this.#client.call("POST", this.#path + "/signals", { body: { signal: "SIGKILL" } });
    } catch (error) {
      if (!(error instanceof SandboxError && error.status === 409)) throw error;
    }
  }
}

export async function startPTY(client: Client, path: string, enabled: boolean, options: PTYOptions = {}): Promise<PTY> {
  if (!enabled) throw new SandboxError("A PTY requires a Linux image and a VMPal Settings or Fleet client key.");
  const { argv, cols = 80, rows = 24, cwd = "/workspace", user, env, timeout = 0 } = options;
  const base = toolbox(path) + "/processes";
  const body = {
    kind: "pty", stdin: "open", argv, cwd: absolute(cwd), user, env,
    timeoutMs: processTimeout(timeout), terminal: dimensions(cols, rows),
  };
  // A process launch has no idempotency key, so never replay it.
  const { id } = await client.call<{ id: string }>("POST", base, { body });
  return new PTY(client, base, id);
}
