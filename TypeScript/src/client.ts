import { randomUUID } from "node:crypto";
import http from "node:http";
import https from "node:https";
import { isIPv4, type Socket } from "node:net";
import os from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { CapacityError, failure, readFailure, SandboxError } from "./errors.ts";
export { SandboxError } from "./errors.ts";

export const CHUNK = 1 << 18;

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
export interface TransferOptions {
  /** Cumulative payload bytes, including tar entries on archive routes and excluding multipart framing. */
  onProgress?: (bytesTransferred: number) => void;
  /** Cancel streaming and discard any staged download. */
  signal?: AbortSignal;
}

export function transferOptions({ onProgress, signal }: TransferOptions): TransferOptions {
  signal?.throwIfAborted();
  if (onProgress !== undefined && typeof onProgress !== "function") throw new SandboxError("onProgress must be a function.");
  return { onProgress, signal };
}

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
    // Stop reading the source as soon as the server refuses the request or the socket closes.
    const write: Write = async (data) => {
      request.signal?.throwIfAborted();
      if (data.length && !answered && !outgoing.destroyed && !outgoing.write(data)) {
        await new Promise<void>((resolve) => (resume = resolve));
      }
      if (answered || outgoing.destroyed) throw new SandboxError("Connection closed during upload.");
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

type Raw = boolean | "video";

async function read(response: http.IncomingMessage, raw: Raw = false): Promise<Buffer> {
  const limit = raw === "video" ? 32 << 20 : raw ? 64 << 20 : Infinity;
  const message = raw === "video" ? "Recording exceeds 32 MiB." : "Screenshot exceeds 64 MiB.";
  if (Number(response.headers["content-length"]) > limit) {
    response.destroy();
    throw new SandboxError(message);
  }
  const parts: Buffer[] = [];
  let length = 0;
  for await (const part of response) {
    length += part.length;
    if (length > limit) throw new SandboxError(message);
    parts.push(part as Buffer);
  }
  return Buffer.concat(parts, length);
}

export async function answer(response: http.IncomingMessage, raw: Raw = false): Promise<unknown> {
  if ((response.statusCode ?? 0) >= 300) throw await readFailure(response);
  const body = await read(response, raw);
  if (raw === "video" && response.headers["content-type"]?.split(";")[0]?.trim().toLowerCase() !== "video/mp4") {
    throw new SandboxError("Expected an MP4 recording.");
  }
  if (raw) return body;
  return body.length ? JSON.parse(body.toString()) : {};
}

function endpoint(url: string, key: string, local = false, variable = "sandbox URL"): Address {
  const invalid = local ? "VMPal returned an invalid local sandbox endpoint." : "Invalid " + variable + ".";
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    throw new SandboxError(invalid);
  }
  if (typeof url !== "string" || typeof key !== "string" || !key.trim() || /[^\x20-\x7e]/.test(key) || !/^https?:\/\/[^/?#@]+(?:\/|$)/i.test(url) ||
      /[\s\\\x00-\x1f\x7f]|%(?![0-9a-f]{2})/i.test(url) || !parsed.hostname || parsed.port === "0" || parsed.search || parsed.hash) {
    throw new SandboxError(invalid);
  }
  if (local) {
    const loopback = parsed.hostname === "[::1]" || (isIPv4(parsed.hostname) && parsed.hostname.startsWith("127."));
    if (!loopback || parsed.protocol !== "http:" || parsed.pathname !== "/v1") throw new SandboxError(invalid);
  }
  return { url: url.replace(/\/+$/, ""), key };
}

/** Supply one complete client credential pair, or a local discovery socket. */
export type SandboxClientOptions =
  | { url: string; apiKey: string; socket?: never }
  | { socket: string; url?: never; apiKey?: never };

/** Never fall back to another host when an explicit setting is incomplete. */
function configured(options?: SandboxClientOptions): Address | Discovery {
  if (options !== undefined) {
    if (!options || typeof options !== "object" || Array.isArray(options) ||
        Object.keys(options).some(key => !["socket", "url", "apiKey"].includes(key))) {
      throw new SandboxError("Supply url and apiKey together, or a local socket.");
    }
    if ("socket" in options) {
      const { socket } = options;
      if ("url" in options || "apiKey" in options || typeof socket !== "string" || !path.isAbsolute(socket) || socket.includes("\0")) {
        throw new SandboxError("Supply an absolute VMPal socket path on its own.");
      }
      return { socket };
    }
    if (!options.url || !options.apiKey) throw new SandboxError("Supply url and apiKey together.");
    return endpoint(options.url, options.apiKey);
  }

  const { VMPAL_V1_API_URL: url, VMPAL_API_KEY: key } = process.env;
  if (url || key) {
    if (!url || !key?.trim()) throw new SandboxError("Set VMPAL_V1_API_URL and VMPAL_API_KEY together.");
    return endpoint(url, key, false, "VMPAL_V1_API_URL");
  }
  if (process.env.VMPAL_SANDBOX_URL || process.env.VMPAL_SANDBOX_KEY) {
    throw new SandboxError("VMPAL_SANDBOX_URL and VMPAL_SANDBOX_KEY were removed. Use VMPAL_V1_API_URL and VMPAL_API_KEY together, or VMPAL_SANDBOX_SOCKET for local discovery.");
  }
  return discovery();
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
  if (response.statusCode !== 200) throw failure(response, body);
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

function socketPath(): string {
  return process.env.VMPAL_SANDBOX_SOCKET || path.join(os.homedir(), ".vmpal", "docker.sock");
}

function discovery(): Discovery {
  const socket = socketPath();
  if (latest?.socket !== socket) latest = { socket };
  return latest;
}

// Each sandbox and its commands, files and desktop share one configuration.
// Only a discovered endpoint may refresh its temporary key.
export class Client {
  readonly #target: Address | Discovery;
  readonly #buildSocket: string;

  constructor(options?: SandboxClientOptions) {
    this.#target = configured(options);
    this.#buildSocket = "socket" in this.#target ? this.#target.socket : socketPath();
  }

  /** Settings keys and Fleet share the same image API. */
  get keyed(): boolean {
    return "url" in this.#target;
  }

  /** Project credentials may only be provisioned at a local Settings endpoint. */
  get localSettings(): boolean {
    if (!("url" in this.#target)) return false;
    const { hostname, pathname } = new URL(this.#target.url);
    return pathname === "/" && (hostname === "[::1]" || (isIPv4(hostname) && hostname.startsWith("127.")));
  }

  /** Local builds never use the configured API origin, credentials or a Docker remote. */
  buildSocket(): string {
    if (process.platform === "win32" || ("url" in this.#target && !this.localSettings)) {
      throw new SandboxError("Building images requires local VMPal on macOS or Linux, with discovery or a Settings key.");
    }
    const socket = this.#buildSocket;
    if (!path.isAbsolute(socket) || socket.includes("\0")) throw new SandboxError("Use an absolute VMPal socket path.");
    return socket;
  }

  redactBuildLog(text: string): string {
    if (!("url" in this.#target)) return text;
    return text.replaceAll(this.#target.url, "[endpoint]").replaceAll(this.#target.key, "[key]");
  }

  /** Configured endpoint for signed links. Never includes the API key. */
  get apiURL(): string | undefined {
    return "url" in this.#target ? this.#target.url : undefined;
  }

  /** Never delegate our client key as a sandbox token. */
  isClientKey(token: string): boolean {
    return "key" in this.#target && token === this.#target.key;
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
    request.signal?.throwIfAborted();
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

  /** Only sandbox creation can opt in to resubmission after a capacity refusal. */
  async submitCreate<T>(path: "/sandboxes" | "/sandboxes/from-vm", body: object, deadline: number,
    capacityRetry = 0, signal?: AbortSignal): Promise<T> {
    if (!Number.isFinite(capacityRetry) || capacityRetry < 0 || (!this.keyed && capacityRetry !== 0)) {
      throw new SandboxError("capacityRetry requires nonnegative seconds and a Settings or Fleet key.");
    }
    // Freeze nested options and the idempotency key before yielding to application code.
    const payload = capacityRetry ? JSON.parse(JSON.stringify(body)) : body;
    let until: number | undefined;
    let delay = 1000;
    for (;;) {
      signal?.throwIfAborted();
      try {
        return await this.call<T>("POST", path, { body: payload, again: until === undefined,
          timeoutMs: deadline - Date.now(), signal });
      } catch (error) {
        if (!capacityRetry || !(error instanceof CapacityError)) throw error;
        signal?.throwIfAborted();
        // Only schedule another POST inside the retry window. An accepted
        // request keeps its normal startup deadline so its ID can be read.
        until ??= Math.min(deadline, Date.now() + capacityRetry * 1000);
        const wait = error.retryAfter === undefined ? delay : Math.max(100, Math.ceil(error.retryAfter * 1000));
        if (wait >= until - Date.now() || wait > 2147483647) throw error;
        await sleep(wait, undefined, { signal });
        signal?.throwIfAborted();
        if (Date.now() >= until) throw error;
        delay = Math.min(delay * 2, 8000);
      }
    }
  }

  /** A JSON request. again: a connection that drops is tried once more (only for what's safe to ask twice). */
  async call<T>(
    method: string,
    path: string,
    { query, body, wait = 0, again = false, timeoutMs, idleTimeoutMs = (wait + 60) * 1000, raw = false, signal, ifMatch, onETag, onStatus }: {
      query?: Query; body?: unknown; wait?: number; again?: boolean; timeoutMs?: number; raw?: Raw; signal?: AbortSignal;
      /** Override the normal socket inactivity limit for synchronous operations such as disk copies. */
      idleTimeoutMs?: number;
      ifMatch?: string;
      onETag?: (value: string | undefined) => void;
      onStatus?: (status: number | undefined) => void;
    } = {},
  ): Promise<T> {
    const data = body === undefined ? undefined : Buffer.from(JSON.stringify(body));
    const headers: Record<string, string | number> = data
      ? { "Content-Type": "application/json", "Content-Length": data.length }
      : method === "POST" || method === "PUT"
        ? { "Content-Length": 0 }
        : {};
    if (ifMatch !== undefined) headers["If-Match"] = ifMatch;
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
        const result = await answer(response, raw);
        onStatus?.(response.statusCode);
        if (onETag) {
          const tags = response.headersDistinct.etag;
          onETag(tags?.length === 1 ? tags[0] : undefined);
        }
        return result as T;
      } catch (error) {
        signal?.throwIfAborted();
        if (error instanceof SandboxError || !again || attempt > 1) throw dropped(error);
      }
    }
  }

  /** Stream raw data to the native API or a single multipart file to the toolbox. */
  async upload(path: string, query: Query, send: (write: Write) => Promise<void>, multipart = false,
               { signal, onProgress }: TransferOptions = {}): Promise<void> {
    const headers: Record<string, string> = { "Transfer-Encoding": "chunked" };
    const boundary = multipart ? randomUUID() : undefined;
    if (boundary) headers["Content-Type"] = "multipart/form-data; boundary=" + boundary;
    let ours: unknown;
    try {
      const response = await this.open({
        method: multipart ? "POST" : "PUT", signal,
        path,
        query,
        headers,
        timeout: 600_000,
        send: async (write) => {
          if (boundary) {
            await write(Buffer.from("--" + boundary + '\r\nContent-Disposition: form-data; name="file"; filename="upload"\r\n' +
              "Content-Type: application/octet-stream\r\n\r\n"));
          }
          let bytes = 0;
          try {
            await send(async part => {
              await write(part);
              signal?.throwIfAborted();
              bytes += part.length;
              if (part.length) onProgress?.(bytes);
              signal?.throwIfAborted();
            });
            if (!bytes) onProgress?.(0);
            signal?.throwIfAborted();
          } catch (error) {
            ours = error;
            throw error;
          }
          if (boundary) await write(Buffer.from("\r\n--" + boundary + "--\r\n"));
        },
      });
      await answer(response);
      signal?.throwIfAborted();
    } catch (error) {
      signal?.throwIfAborted();
      throw error === ours ? error : dropped(error);
    }
  }

  async *download(path: string, query: Query, { signal, onProgress }: TransferOptions = {}): AsyncGenerator<Buffer> {
    let bytes = 0;
    for await (const part of this.#download(path, query, signal)) {
      signal?.throwIfAborted();
      bytes += part.length;
      onProgress?.(bytes);
      signal?.throwIfAborted();
      yield part;
    }
    if (!bytes) onProgress?.(0);
    signal?.throwIfAborted();
  }

  async *#download(path: string, query: Query, signal?: AbortSignal): AsyncGenerator<Buffer> {
    let response: http.IncomingMessage | undefined;
    try {
      response = await this.open({ method: "GET", path, query, signal, timeout: 600_000 });
      if ((response.statusCode ?? 0) >= 300) await answer(response);
      for await (const part of response) yield part as Buffer;
    } catch (error) {
      signal?.throwIfAborted();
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
