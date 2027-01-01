import { randomUUID } from "node:crypto";
import http from "node:http";
import https from "node:https";
import { isIPv4, type Socket } from "node:net";
import os from "node:os";
import path from "node:path";

export const CHUNK = 1 << 18;

/** VMPal refused or couldn't do it. status is its HTTP status, 0 when there was no answer. */
export class SandboxError extends Error {
  readonly status: number;

  constructor(message: string, status = 0, options?: ErrorOptions) {
    super(message, options);
    this.name = "SandboxError";
    this.status = status;
  }
}

/** Nothing answers on this computer: Containers is off, or VMPal isn't installed. */
export class VMPalNotRunning extends SandboxError {
  constructor(
    message = "Sandboxes run in VMPal's container engine, which isn't running. " +
      "Turn Containers on: VMPal › Settings › Containers, or vmpal containers on.",
    options?: ErrorOptions,
  ) {
    super(message, 0, options);
    this.name = "VMPalNotRunning";
  }
}

export type Query = Record<string, string | number>;
export type Write = (data: Uint8Array) => Promise<void>;
type Address = { url: string; key: string };

type Request = {
  method: string;
  path: string;
  query?: Query;
  headers?: Record<string, string | number>;
  /** Milliseconds without a byte either way. */
  timeout: number;
  send?: (write: Write) => Promise<void>;
  opened?: (request: http.ClientRequest) => void;
  signal?: AbortSignal;
};

function errorCode(error: unknown): string {
  return (error as NodeJS.ErrnoException | undefined)?.code ?? "";
}

function transmit(options: https.RequestOptions, secure: boolean, request: Request): Promise<http.IncomingMessage> {
  return new Promise((resolve, reject) => {
    const outgoing = (secure ? https : http).request({ ...options, agent: false, signal: request.signal });
    let answered = false;
    outgoing.setTimeout(request.timeout, () => outgoing.destroy(new Error(`no answer in ${request.timeout / 1000} seconds`)));
    // Without the check, a body cut short by an early answer (an error) would hide that answer.
    outgoing.on("error", (error) => {
      if (!answered) reject(error);
    });
    outgoing.on("response", (response) => {
      answered = true;
      resolve(response);
    });
    request.opened?.(outgoing);
    if (!request.send) {
      outgoing.end();
      return;
    }
    let resume = () => {};
    outgoing.on("drain", () => resume());
    outgoing.on("close", () => resume());
    // Never fails: what broke the connection is told once, by the request's own error or answer.
    const write: Write = async (data) => {
      if (data.length && !outgoing.destroyed && !outgoing.write(data)) await new Promise<void>((resolve) => (resume = resolve));
    };
    request.send(write).then(
      () => outgoing.end(),
      (error) => {
        reject(error);
        outgoing.destroy();
      },
    );
  });
}

async function read(response: http.IncomingMessage): Promise<Buffer> {
  const parts: Buffer[] = [];
  for await (const part of response) parts.push(part as Buffer);
  return Buffer.concat(parts);
}

function failure(status: number, body: Buffer): SandboxError {
  try {
    const message = (JSON.parse(body.toString()) as { message?: unknown }).message;
    if (typeof message === "string") return new SandboxError(message, status);
  } catch {}
  return new SandboxError(`VMPal answered ${status}.`, status);
}

async function answer(response: http.IncomingMessage, raw = false): Promise<unknown> {
  const body = await read(response);
  const status = response.statusCode ?? 0;
  if (status >= 300) throw failure(status, body);
  if (raw) return body;
  return body.length ? JSON.parse(body.toString()) : {};
}

function endpoint(url: string, key: string, local = false, variable = "VMPAL_SANDBOX_URL"): Address {
  const invalid = local ? "VMPal returned an invalid local sandbox endpoint." : "Invalid " + variable + ".";
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    throw new SandboxError(invalid);
  }
  if (typeof url !== "string" || typeof key !== "string" || !key || !/^https?:\/\/[^/?#@]+(?:\/|$)/i.test(url) ||
      /[\s\\\x00-\x1f\x7f]|%(?![0-9a-f]{2})/i.test(url) || !parsed.hostname || parsed.port === "0" || parsed.search || parsed.hash) {
    throw new SandboxError(invalid);
  }
  if (local) {
    const loopback = parsed.hostname === "[::1]" || (isIPv4(parsed.hostname) && parsed.hostname.startsWith("127."));
    if (!loopback || parsed.protocol !== "http:" || parsed.pathname !== "/v1") throw new SandboxError(invalid);
  }
  return { url: url.replace(/\/+$/, ""), key };
}

// Only the legacy VMPAL_SANDBOX_URL pair distinguishes the engine API by path.
// The client address from Settings has no path. Fleet includes its routing prefix.
const envPairs = [
  ["VMPAL_V1_API_URL", "VMPAL_API_KEY"],
  ["VMPAL_SANDBOX_URL", "VMPAL_SANDBOX_KEY"],
  ["DAYTONA_V2_API_URL", "DAYTONA_API_KEY"],
] as const;

/** Keep credentials paired. Never fall back to another host on a configuration error. */
function configured(): (Address & { fleet: boolean }) | undefined {
  const pairs = envPairs.filter(([u, k]) => process.env[u] || process.env[k]);
  if (!pairs.length) return undefined;
  if (pairs.length > 1) {
    throw new SandboxError("Use only one URL and key pair. Found settings for " + pairs.map(([u]) => u).join(", ") + ".");
  }
  const [urlName, keyName] = pairs[0]!;
  const url = process.env[urlName], key = process.env[keyName];
  if (!url || !key?.trim()) throw new SandboxError(`Set ${urlName} and ${keyName} together.`);
  const checked = endpoint(url, key, false, urlName);
  return { ...checked, fleet: urlName !== "VMPAL_SANDBOX_URL" || checked.url.endsWith("/v1/sandbox") };
}

async function askEngine(socketPath: string): Promise<Address> {
  if (process.platform === "win32") throw new VMPalNotRunning("On Windows, set VMPAL_V1_API_URL and VMPAL_API_KEY from VMPal Settings › Sandboxes › Add Client.");
  let response: http.IncomingMessage;
  let body: Buffer;
  try {
    response = await transmit({ socketPath, method: "POST", path: "/_vmpal/sandbox-api", headers: { Connection: "close" } }, false, {
      method: "POST",
      path: "",
      timeout: 30_000,
    });
    body = await read(response);
  } catch (error) {
    throw new VMPalNotRunning(undefined, { cause: error });
  }
  if (response.statusCode === 404) throw new SandboxError("This VMPal has no sandbox API yet: update VMPal, then try again.", 404);
  if (response.statusCode !== 200) throw failure(response.statusCode ?? 0, body);
  const found = JSON.parse(body.toString());
  if (found?.api !== 1) throw new SandboxError("VMPal returned an invalid local sandbox endpoint.");
  return endpoint(found.url, found.key, true);
}

function dropped(error: unknown): SandboxError {
  if (error instanceof SandboxError) return error;
  const { message } = error as Error;
  return new SandboxError(`The connection to VMPal dropped: ${message || errorCode(error)}`, 0, { cause: error });
}

// Share discovery across handles using the same socket. Keep at most one
// socket cached globally. Older handles retain their own discovery record.
type Discovery = { socket: string; found?: Promise<Address> };
let latest: Discovery | undefined;

function discovery(): Discovery {
  const socket = process.env.VMPAL_SANDBOX_SOCKET || path.join(os.homedir(), ".vmpal", "docker.sock");
  if (latest?.socket !== socket) latest = { socket };
  return latest;
}

// Each sandbox and its commands, files and desktop share one configuration.
// Only a discovered endpoint may refresh its temporary key.
export class Client {
  readonly #target = configured() ?? discovery();

  /** Local client keys and Fleet share the Daytona-compatible image API. */
  get keyed(): boolean {
    return "fleet" in this.#target && this.#target.fleet;
  }

  async #address(stale?: Address): Promise<Address> {
    const target = this.#target;
    if ("url" in target) return target;
    if (target.found) {
      if (!stale) return target.found;
      const known = await target.found;
      if (known.url !== stale.url || known.key !== stale.key) return known;
    }
    const asked = askEngine(target.socket);
    target.found = asked;
    asked.catch(() => {
      if (target.found === asked) target.found = undefined;
    });
    return asked;
  }

  /**
   * Sends a request and gives its response. The engine's address and key are new each time it starts: a refused connection or
   * key is asked for once more, before anything was sent.
   */
  async open(request: Request): Promise<http.IncomingMessage> {
    let address = await this.#address();
    for (let attempt = 1; ; attempt++) {
      const url = new URL(address.url);
      const query = new URLSearchParams();
      for (const [name, value] of Object.entries(request.query ?? {})) query.set(name, String(value));
      const options = {
        hostname: url.hostname.replace(/^\[|\]$/g, ""),
        port: url.port || undefined,
        method: request.method,
        path: url.pathname.replace(/\/+$/, "") + request.path + (query.size ? `?${query}` : ""),
        headers: { ...request.headers, Authorization: `Bearer ${address.key}`, Connection: "close" },
      };
      let response: http.IncomingMessage;
      try {
        response = await transmit(options, url.protocol === "https:", request);
      } catch (error) {
        if (errorCode(error) !== "ECONNREFUSED") throw error;
        const fresh = attempt === 1 ? await this.#address(address) : address;
        if (fresh.url === address.url && fresh.key === address.key) throw new VMPalNotRunning(undefined, { cause: error });
        address = fresh;
        continue;
      }
      if (response.statusCode === 401 && attempt === 1 && !request.send) {
        const fresh = await this.#address(address);
        if (fresh.url !== address.url || fresh.key !== address.key) {
          response.destroy();
          address = fresh;
          continue;
        }
      }
      return response;
    }
  }

  /** A JSON request. again: a connection that drops is tried once more (only for what's safe to ask twice). */
  async call<T>(
    method: string,
    path: string,
    { query, body, wait = 0, again = false, timeoutMs, idleTimeoutMs = (wait + 60) * 1000, raw = false, signal }: {
      query?: Query; body?: unknown; wait?: number; again?: boolean; timeoutMs?: number; raw?: boolean; signal?: AbortSignal;
      /** Override the normal socket inactivity limit for synchronous operations such as disk copies. */
      idleTimeoutMs?: number;
    } = {},
  ): Promise<T> {
    const data = body === undefined ? undefined : Buffer.from(JSON.stringify(body));
    const headers: Record<string, string | number> = data
      ? { "Content-Type": "application/json", "Content-Length": data.length }
      : method === "POST" || method === "PUT"
        ? { "Content-Length": 0 }
        : {};
    for (let attempt = 1; ; attempt++) {
      try {
        signal?.throwIfAborted();
        const response = await this.open({
          method, signal,
          path,
          query: wait ? { ...query, wait } : query,
          headers,
          timeout: Math.max(1, Math.min(idleTimeoutMs, timeoutMs ?? Infinity, 2_147_483_647)),
          send: data ? (write) => write(data) : undefined,
        });
        return (await answer(response, raw)) as T;
      } catch (error) {
        signal?.throwIfAborted();
        if (error instanceof SandboxError || !again || attempt > 1) throw dropped(error);
      }
    }
  }

  /** Stream raw data to the native API or a single multipart file to the toolbox. */
  async upload(path: string, query: Query, send: (write: Write) => Promise<void>, multipart = false): Promise<void> {
    const headers: Record<string, string> = { "Transfer-Encoding": "chunked" };
    const boundary = multipart ? randomUUID() : undefined;
    if (boundary) headers["Content-Type"] = "multipart/form-data; boundary=" + boundary;
    let ours: unknown;
    try {
      const response = await this.open({
        method: multipart ? "POST" : "PUT",
        path,
        query,
        headers,
        timeout: 600_000,
        send: async (write) => {
          if (boundary) {
            await write(Buffer.from("--" + boundary + '\r\nContent-Disposition: form-data; name="file"; filename="upload"\r\n' +
              "Content-Type: application/octet-stream\r\n\r\n"));
          }
          await send(write).catch((error) => {
            ours = error;
            throw error;
          });
          if (boundary) await write(Buffer.from("\r\n--" + boundary + "--\r\n"));
        },
      });
      await answer(response);
    } catch (error) {
      throw error === ours ? error : dropped(error);
    }
  }

  async *download(path: string, query: Query): AsyncGenerator<Buffer> {
    let response: http.IncomingMessage | undefined;
    try {
      response = await this.open({ method: "GET", path, query, timeout: 600_000 });
      if ((response.statusCode ?? 0) >= 300) await answer(response);
      for await (const part of response) yield part as Buffer;
    } catch (error) {
      throw dropped(error);
    } finally {
      response?.destroy();
    }
  }

  /** Keeps GET path open, again after a drop, without keeping this program running. close ends it. */
  hold(path: string): { close(): void } {
    let closed = false;
    let current: http.ClientRequest | undefined;
    const run = async () => {
      while (!closed) {
        try {
          const response = await this.open({
            method: "GET",
            path,
            timeout: 60_000,
            opened: (request) => {
              current = request;
              request.on("socket", (socket: Socket) => socket.unref());
              if (closed) request.destroy();
            },
          });
          const status = response.statusCode ?? 0;
          if (status >= 400 && status < 500) return;
          for await (const part of response) if ((part as Buffer).includes("ended")) return;
        } catch {}
        if (!closed) await new Promise((resolve) => setTimeout(resolve, 500).unref());
      }
    };
    void run();
    return {
      close() {
        closed = true;
        current?.destroy();
      },
    };
  }
}
