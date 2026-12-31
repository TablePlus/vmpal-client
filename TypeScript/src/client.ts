import http from "node:http";
import https from "node:https";
import type { Socket } from "node:net";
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
};

function errorCode(error: unknown): string {
  return (error as NodeJS.ErrnoException | undefined)?.code ?? "";
}

function transmit(options: https.RequestOptions, secure: boolean, request: Request): Promise<http.IncomingMessage> {
  return new Promise((resolve, reject) => {
    const outgoing = (secure ? https : http).request({ ...options, agent: false });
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

async function answer(response: http.IncomingMessage): Promise<unknown> {
  const body = await read(response);
  const status = response.statusCode ?? 0;
  if (status >= 300) throw failure(status, body);
  return body.length ? JSON.parse(body.toString()) : {};
}

async function askEngine(): Promise<Address> {
  if (process.platform === "win32") throw new VMPalNotRunning("For Windows hosts, use a Daytona SDK with a VMPal sandbox client key.");
  const socketPath = process.env.VMPAL_SANDBOX_SOCKET || path.join(os.homedir(), ".vmpal", "docker.sock");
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
  return JSON.parse(body.toString()) as Address;
}

function dropped(error: unknown): SandboxError {
  if (error instanceof SandboxError) return error;
  const { message } = error as Error;
  return new SandboxError(`The connection to VMPal dropped: ${message || errorCode(error)}`, 0, { cause: error });
}

/** The sandbox API (docs/api.md): VMPAL_SANDBOX_URL and VMPAL_SANDBOX_KEY, else this computer's VMPal. */
class Client {
  #found: Promise<Address> | undefined;

  async #address(stale?: Address): Promise<Address> {
    const url = process.env.VMPAL_SANDBOX_URL;
    const key = process.env.VMPAL_SANDBOX_KEY;
    if (url) {
      if (!key) throw new SandboxError("VMPAL_SANDBOX_URL is set without VMPAL_SANDBOX_KEY.");
      return { url, key };
    }
    const known = await this.#found?.catch(() => undefined);
    if (known && !(stale && known.url === stale.url && known.key === stale.key)) return known;
    const asked = askEngine();
    this.#found = asked;
    asked.catch(() => {
      if (this.#found === asked) this.#found = undefined;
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
    { query, body, wait = 0, again = false }: { query?: Query; body?: unknown; wait?: number; again?: boolean } = {},
  ): Promise<T> {
    const data = body === undefined ? undefined : Buffer.from(JSON.stringify(body));
    const headers: Record<string, string | number> = data
      ? { "Content-Type": "application/json", "Content-Length": data.length }
      : method === "POST" || method === "PUT"
        ? { "Content-Length": 0 }
        : {};
    for (let attempt = 1; ; attempt++) {
      try {
        const response = await this.open({
          method,
          path,
          query: wait ? { ...query, wait } : query,
          headers,
          timeout: (wait + 60) * 1000,
          send: data ? (write) => write(data) : undefined,
        });
        return (await answer(response)) as T;
      } catch (error) {
        if (error instanceof SandboxError || !again || attempt > 1) throw dropped(error);
      }
    }
  }

  /** PUTs what send gives to its argument, as it comes. */
  async upload(path: string, query: Query, send: (write: Write) => Promise<void>): Promise<void> {
    let ours: unknown;
    try {
      const response = await this.open({
        method: "PUT",
        path,
        query,
        headers: { "Transfer-Encoding": "chunked" },
        timeout: 600_000,
        send: (write) =>
          send(write).catch((error) => {
            ours = error;
            throw error;
          }),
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

export const client = new Client();
