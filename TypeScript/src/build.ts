import { randomUUID } from "node:crypto";
import http from "node:http";
import { createConnection, type Socket } from "node:net";
import { inspect } from "node:util";
import { resource } from "./lifecycle.ts";
import { answer, type Client, SandboxError } from "./client.ts";
import { packBuild } from "./tar.ts";

export interface BuildOptions {
  /** Opt in to uploading this context to Fleet. Use a unique image name. Network must be off. */
  fleetName?: string;
  /** In-memory files relative to the context root. The SDK supplies Dockerfile. */
  files?: Record<string, string | Uint8Array>;
  platform?: "linux/arm64" | "linux/amd64";
  /** Maximum seconds for engine verification and the build together. Defaults to 600. */
  timeout?: number;
  /** Live build output, which may contain sensitive information. */
  onLog?: (chunk: string) => void;
  /** Network access for build steps only. Defaults to off. */
  network?: "off" | "internet";
}

export interface BuildResult {
  id: string;
  /** Local sha256 digest or Fleet image ID. Empty on a failed build. */
  imageID: string;
  status: "ready" | "failed";
  logs: string;
  truncated: boolean;
  startedAt: string;
  durationMs: number;
}

const logLimit = 64 << 10;

function visible(item: BuildResult): BuildResult {
  return Object.defineProperty({ ...item }, inspect.custom, {
    value(this: BuildResult) { return { ...this, logs: "[redacted]" }; },
  });
}

export function listBuilds(history: BuildResult[], imageID?: string): BuildResult[] {
  return history.filter(item => !imageID || imageID === item.imageID).map(visible);
}

function context(dockerfile: string, files: BuildOptions["files"] = {}): Buffer {
  if (typeof dockerfile !== "string" || !dockerfile.trim() || /[\0\p{Cs}]/u.test(dockerfile) ||
      Buffer.byteLength(dockerfile) > (1 << 20)) {
    throw new SandboxError("Supply a nonempty Dockerfile up to 1 MiB without NUL characters.");
  }
  if (!files || typeof files !== "object" || ![Object.prototype, null].includes(Object.getPrototypeOf(files))) {
    throw new SandboxError("Use a map of file names to strings or Uint8Arrays.");
  }
  const keys = Object.keys(files);
  if (keys.length > 1024) throw new SandboxError("Builds accept at most 1024 additional files.");
  const entries = new Map([["Dockerfile", Buffer.from(dockerfile)]]);
  let total = Buffer.byteLength(dockerfile);
  for (const name of keys.sort()) {
    const parts = name.split("/");
    if (Buffer.byteLength(name) > 100 || /[:\\\p{Cc}\p{Cs}]/u.test(name) ||
        parts.some(part => !part || part === "." || part === "..") || parts[0]!.toLowerCase() === "dockerfile") {
      throw new SandboxError("Use safe relative POSIX paths up to 100 UTF-8 bytes. Dockerfile is reserved.");
    }
    // Lexical order places each parent before every possible descendant.
    for (let i = 1; i < parts.length; i++) {
      if (entries.has(parts.slice(0, i).join("/"))) throw new SandboxError("A file cannot also be a directory.");
    }
    const data = files[name];
    if (typeof data !== "string" && !(data instanceof Uint8Array)) {
      throw new SandboxError("Build files must be strings or Uint8Arrays.");
    }
    if (typeof data === "string" && /\p{Cs}/u.test(data)) throw new SandboxError("Use valid UTF-8 for text files.");
    total += Buffer.byteLength(data);
    if (total > (16 << 20)) throw new SandboxError("Build files and Dockerfile together must fit in 16 MiB.");
    entries.set(name, typeof data === "string" ? Buffer.from(data, "utf8") : Buffer.from(data));
  }
  return packBuild(entries);
}

/** Keep a byte-bounded tail even if the build prints many tiny fragments. */
class Output {
  readonly #buffer = Buffer.alloc(logLimit);
  #position = 0;
  #total = 0;

  append(text: string): void {
    const bytes = Buffer.from(text);
    this.#total += bytes.length;
    if (bytes.length >= logLimit) {
      bytes.copy(this.#buffer, 0, bytes.length - logLimit);
      this.#position = 0;
    } else {
      const copied = bytes.copy(this.#buffer, this.#position);
      if (copied < bytes.length) bytes.copy(this.#buffer, 0, copied);
      this.#position = (this.#position + bytes.length) % logLimit;
    }
  }

  tail(): Pick<BuildResult, "logs" | "truncated"> {
    if (this.#total <= logLimit) return { logs: this.#buffer.toString("utf8", 0, this.#total), truncated: false };
    const data = Buffer.concat([this.#buffer.subarray(this.#position), this.#buffer.subarray(0, this.#position)]);
    let start = 0;
    while ((data[start]! & 0xc0) === 0x80) start++;
    return { logs: data.toString("utf8", start), truncated: true };
  }
}

// Pin this build to one Unix connection. If the verified engine closes its
// socket, never dial a replacement that might now own the same path.
function buildAgent(socketPath: string): http.Agent {
  const agent = new http.Agent({ keepAlive: true, maxSockets: 1, maxFreeSockets: 1 });
  let peer: Socket | undefined;
  agent.createConnection = (_, done) => {
    if (!peer) return peer = createConnection({ path: socketPath });
    done?.(new SandboxError("The verified VMPal connection closed before the build."), peer);
  };
  return agent;
}

// No API key, registry credentials, redirect handling, TCP fallback or retries.
function request(agent: http.Agent, path: string, signal: AbortSignal, body?: Buffer): Promise<http.IncomingMessage> {
  return new Promise((resolve, reject) => {
    const req = http.request({ agent, path, signal, method: body ? "POST" : "GET",
      headers: body ? { "Content-Type": "application/x-tar", "Content-Length": body.length } : {} }, res => {
      if (res.statusCode !== 200) {
        res.destroy();
        reject(new SandboxError(body ? "VMPal refused the image build." : "Could not verify the VMPal socket.", res.statusCode));
      } else resolve(res);
    });
    req.on("error", reject);
    req.end(body);
  });
}

async function verify(agent: http.Agent, signal: AbortSignal): Promise<void> {
  const response = await request(agent, "/version", signal);
  const peer = response.socket;
  const parts: Buffer[] = [];
  let bytes = 0;
  for await (const part of response) {
    bytes += part.length;
    if (bytes > (64 << 10)) throw new SandboxError("Invalid VMPal version response.");
    parts.push(part);
  }
  let version;
  try { version = JSON.parse(Buffer.concat(parts, bytes).toString()); } catch {}
  if (version?.GitCommit !== "vmpal") throw new SandboxError("The selected socket is not a VMPal engine.");
  if (!response.complete || !peer?.writable || peer.destroyed || /\bclose\b/i.test(response.headers.connection ?? "")) {
    throw new SandboxError("The verified VMPal connection closed before the build.");
  }
}

async function readBuild(response: http.IncomingMessage, append: (text: string) => void): Promise<string> {
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let pending = "", imageID = "";
  const invalid = () => new SandboxError("Invalid build response from VMPal.");
  const line = (raw: string) => {
    if (!raw.trim()) return;
    if (Buffer.byteLength(raw) > (1 << 20)) throw invalid();
    let event;
    try { event = JSON.parse(raw); } catch { throw invalid(); }
    if (!event || typeof event !== "object" || Array.isArray(event)) throw invalid();
    if (event.stream !== undefined) {
      if (typeof event.stream !== "string") throw invalid();
      append(event.stream);
    }
    if ("errorDetail" in event || "error" in event) {
      const message = event.errorDetail?.message || event.error;
      if (typeof message === "string") append(message);
      throw new SandboxError("Image build failed. Inspect listBuilds() for details.");
    }
    if ("aux" in event) {
      const id = event.aux?.ID;
      if (typeof id !== "string" || !/^sha256:[a-f0-9]{64}$/.test(id) || (imageID && imageID !== id)) throw invalid();
      imageID = id;
    }
  };
  for await (const chunk of response) {
    const lines = (pending + decoder.decode(chunk, { stream: true })).split("\n");
    pending = lines.pop()!;
    if (pending.length > (1 << 20)) throw invalid();
    for (const raw of lines) line(raw);
  }
  line(pending + decoder.decode());
  if (!imageID) throw new SandboxError("VMPal did not return a complete image ID.");
  return imageID;
}

export async function build(client: Client, history: BuildResult[], dockerfile: string, options: BuildOptions = {}, signal?: AbortSignal): Promise<BuildResult> {
  const { fleetName } = options;
  if (fleetName !== undefined && (!client.keyed || client.localSettings || resource(fleetName).startsWith("vmpal-image-")
      || (options.network ?? "off") !== "off")) {
    throw new SandboxError("Use a Fleet client, a unique image name and network off for Fleet builds.");
  }
  const socket = fleetName === undefined ? client.buildSocket() : undefined;
  const { files, platform, timeout = 600, network = "off", onLog } = options;
  if (!Number.isFinite(timeout) || timeout <= 0 || timeout * 1000 > 2147483647) throw new SandboxError("Invalid build timeout.");
  if (onLog !== undefined && typeof onLog !== "function") throw new SandboxError("onLog must be a function.");
  if (network !== "off" && network !== "internet") throw new SandboxError("Build network must be off or internet.");
  if (platform !== undefined && platform !== "linux/arm64" && platform !== "linux/amd64") {
    throw new SandboxError("Use linux/arm64 or linux/amd64 for the build platform.");
  }
  signal?.throwIfAborted();
  const archive = context(dockerfile, files);
  const query = new URLSearchParams({ networkmode: network === "off" ? "none" : "default" });
  if (platform) query.set("platform", platform);
  const started = performance.now(), output = new Output();
  const result: BuildResult = { id: randomUUID(), imageID: "", status: "failed", startedAt: new Date().toISOString(),
    logs: "", truncated: false, durationMs: 0 };
  const abort = new AbortController();
  const agent = socket === undefined ? undefined : buildAgent(socket);
  const cancel = () => abort.abort();
  const timer = setTimeout(cancel, Math.ceil(timeout * 1000));
  signal?.addEventListener("abort", cancel, { once: true });
  try {
    const append = (text: string) => {
      const safe = client.redactBuildLog(text);
      output.append(safe);
      try { onLog?.(safe); } catch { throw new SandboxError("The build log callback failed."); }
    };
    if (agent) {
      await verify(agent, abort.signal);
      const response = await request(agent, "/build?" + query, abort.signal, archive);
      result.imageID = await readBuild(response, append);
    } else {
      const response = await client.open({
        method: "POST", path: "/images/build", query: { name: fleetName!, ...(platform && { platform }) },
        signal: abort.signal, timeout: timeout * 1000,
        headers: { "Content-Type": "application/x-tar", "Content-Length": archive.length },
        send: write => write(archive),
      });
      const data = await answer(response) as { status: string; id: string; logs?: string };
      if (data?.status !== "ready" || typeof data.id !== "string" ||
          !/^vmpal-image-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(data.id) ||
          (data.logs !== undefined && (typeof data.logs !== "string" || data.logs.length > logLimit))) {
        throw new SandboxError("Invalid Fleet build response.");
      }
      if (data.logs) append(data.logs);
      result.imageID = data.id;
    }
    result.status = "ready";
  } catch (error) {
    signal?.throwIfAborted();
    if (abort.signal.aborted) throw new SandboxError("VMPal image build timed out.");
    if (error instanceof SandboxError) throw error;
    throw new SandboxError("Could not complete the image build. Check the VMPal build host.");
  } finally {
    agent?.destroy();
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
    Object.assign(result, output.tail());
    result.logs = client.redactBuildLog(result.logs);
    result.durationMs = Math.round(performance.now() - started);
    history.unshift({ ...result });
    if (history.length > 20) history.pop();
  }
  return visible(result);
}
