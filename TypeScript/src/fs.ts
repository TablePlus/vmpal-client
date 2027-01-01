import { randomUUID } from "node:crypto";
import type { IncomingMessage } from "node:http";
import { StringDecoder } from "node:string_decoder";
import { CHUNK, SandboxError, type Client, type Query, type Write } from "./client.ts";
import { absolute, toolbox } from "./fleet.ts";

export interface FileInfo {
  name: string;
  path: string;
  isDir: boolean;
  size: number;
  mode: string;
  permissions: string;
  owner: string;
  group: string;
  modTime: string;
  modifiedAt: string;
}

export interface FileMatch { file: string; line: number; content: string }
export interface GrepResult { items: FileMatch[]; skipped: string[] }
export interface GlobResult { files: string[]; skipped: string[] }
export interface BulkReadResult { files: Record<string, Buffer>; errors: Record<string, string> }
export interface BulkWriteResult { files: { path: string; bytes: number }[]; errors: string[] }
export type FileEvent = { type: "overflow"; dropped: true } | {
  type: "create" | "write" | "chmod" | "rename" | "remove";
  name: string;
  isDir: boolean;
  timestamp: number;
};
export interface FileWatch {
  /** Request shutdown. Safe inside the event callback. */
  stop(): Promise<void>;
  /** Resolves after the final callback, rejects on an abnormal disconnect or callback error. */
  waitForExit(): Promise<void>;
}

const limit = 16 << 20;
const invalidBatch = () => new SandboxError("Invalid or incomplete file batch response.");

export function checkedPath(name: string): string {
  if (typeof name !== "string" || Buffer.byteLength(name) > 4096 || Buffer.from(name).toString() !== name) {
    throw new SandboxError("Invalid sandbox path.");
  }
  const path = absolute(name);
  if (Buffer.byteLength(path) > 4096) throw new SandboxError("Sandbox path exceeds 4096 bytes.");
  return path;
}

function batchPaths(paths: readonly string[]): string[] {
  if (!Array.isArray(paths) || !paths.length || paths.length > 128) throw new SandboxError("A batch must have 1 to 128 files.");
  const names = Array.from(paths, checkedPath);
  if (new Set(names).size !== names.length) throw new SandboxError("Duplicate path in file batch.");
  return names;
}

async function collect(response: IncomingMessage, maximum = limit): Promise<Buffer> {
  let total = 0;
  const chunks: Buffer[] = [];
  for await (const chunk of response) {
    total += chunk.length;
    if (total > maximum) throw new SandboxError("Sandbox response exceeds the size limit.");
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

// Share the pinned transport between Git and the file API. Never use a URL returned by the sandbox.
export class FileAPI {
  readonly #client: Client;
  readonly #path?: string;

  constructor(client: Client, path: string, enabled: boolean) {
    this.#client = client;
    if (enabled && client.keyed && /^\/sandboxes\/(?!vm_)[\w-]+$/.test(path)) this.#path = toolbox(path);
  }

  protected async request(method: string, route: string, options: {
    query?: Query; headers?: Record<string, string | number>; send?: (write: Write) => Promise<void>; signal?: AbortSignal;
  } = {}): Promise<IncomingMessage> {
    if (!this.#path) throw new SandboxError("Advanced file and Git operations require a Linux image sandbox with a Settings or Fleet client key.");
    const response = await this.#client.open({ method, path: this.#path + route, timeout: route === "/git/clone" ? 600000 : 85000, ...options });
    const status = response.statusCode ?? 0;
    if (status >= 200 && status < 300) return response;
    const data = await collect(response, 1 << 20);
    let message: unknown;
    try { message = JSON.parse(data.toString()).message; } catch {}
    throw new SandboxError(typeof message === "string" ? message : "VMPal answered " + status + ".", status);
  }

  protected async json<T>(method: string, route: string, query?: Query, body?: unknown): Promise<T> {
    const data = body === undefined ? undefined : Buffer.from(JSON.stringify(body));
    const response = await this.request(method, route, {
      query, headers: data ? { "Content-Type": "application/json", "Content-Length": data.length } : undefined,
      send: data ? write => write(data) : undefined,
    });
    const answer = await collect(response);
    return (answer.length ? JSON.parse(answer.toString()) : undefined) as T;
  }
}

export class ExtendedFiles extends FileAPI {
  /** A depth of 1 lists immediate children. */
  async list(path: string, { depth = 1 }: { depth?: number } = {}): Promise<FileInfo[]> {
    if (!Number.isInteger(depth) || depth < 1 || depth > 256) throw new SandboxError("Depth must be between 1 and 256.");
    return this.json("GET", "/files", { path: checkedPath(path), depth });
  }

  async stat(path: string): Promise<FileInfo> {
    return this.json("GET", "/files/info", { path: checkedPath(path) });
  }

  async mkdir(path: string): Promise<void> {
    await this.json("POST", "/files/folder", { path: checkedPath(path) });
  }

  async move(source: string, destination: string): Promise<void> {
    const from = checkedPath(source), to = checkedPath(destination);
    if (from === "/" || to === "/") throw new SandboxError("Cannot move the sandbox root.");
    await this.json("POST", "/files/move", { source: from, destination: to });
  }

  async remove(path: string, { recursive = false }: { recursive?: boolean } = {}): Promise<void> {
    const target = checkedPath(path);
    if (target === "/") throw new SandboxError("Cannot remove the sandbox root.");
    if (typeof recursive !== "boolean") throw new SandboxError("Recursive must be a boolean.");
    await this.json("DELETE", "/files", { path: target, recursive: String(recursive) });
  }

  async #search<T>(route: string, path: string, pattern: string): Promise<T> {
    if (typeof pattern !== "string" || !pattern || pattern.includes("\0") || Buffer.byteLength(pattern) > 4096) {
      throw new SandboxError("Expected a nonempty search pattern of at most 4096 bytes.");
    }
    return this.json("GET", route, { path: checkedPath(path), pattern });
  }

  /** Search recursively for a literal substring in text files. */
  grep(path: string, pattern: string): Promise<GrepResult> {
    return this.#search("/files/find", path, pattern);
  }

  /** Search recursively by base name, for example "*.ts". */
  glob(path: string, pattern: string): Promise<GlobResult> {
    return this.#search("/files/search", path, pattern);
  }

  /** Read at most 128 files and 16 MiB. Check errors for failed reads. Keys are absolute sandbox paths. */
  async readMany(paths: readonly string[]): Promise<BulkReadResult> {
    const names = batchPaths(paths);
    const data = Buffer.from(JSON.stringify({ paths: names }));
    const response = await this.request("POST", "/files/bulk-download", {
      headers: { "Content-Type": "application/json", "Content-Length": data.length },
      send: write => write(data),
    });
    return parseFiles(names, response.headers["content-type"] ?? "", await collect(response, limit + (3 << 20)));
  }

  /** Replace each file atomically. Check errors for partial failures. At most 128 files and 16 MiB. */
  async writeMany(files: Readonly<Record<string, string | Uint8Array>>): Promise<BulkWriteResult> {
    if (!files || typeof files !== "object" || Array.isArray(files)) throw new SandboxError("Expected a map of paths to file contents.");
    const keys = Object.keys(files);
    const names = batchPaths(keys);
    const sizes = new Map<string, number>();
    let bytes = 0;
    const entries = keys.map((key, i) => {
      const value = files[key];
      if (typeof value !== "string" && !(value instanceof Uint8Array)) throw new SandboxError("Expected a string or Uint8Array per file.");
      const size = Buffer.byteLength(value);
      if ((bytes += size) > limit) throw new SandboxError("Batch upload exceeds 16 MiB.");
      sizes.set(names[i]!, size);
      return typeof value === "string" ? Buffer.from(value) : value;
    });
    const boundary = randomUUID();
    const response = await this.request("POST", "/files/bulk-upload", {
      query: { atomic: "true" },
      headers: { "Content-Type": "multipart/form-data; boundary=" + boundary, "Transfer-Encoding": "chunked" },
      send: async write => {
        for (const [i, data] of entries.entries()) {
          const field = "--" + boundary + '\r\nContent-Disposition: form-data; name="files[' + i + '].';
          await write(Buffer.from(field + 'path"\r\n\r\n' + names[i] + "\r\n" +
            field + 'file"; filename="upload"\r\nContent-Type: application/octet-stream\r\n\r\n'));
          for (let offset = 0; offset < data.length; offset += CHUNK) await write(data.subarray(offset, offset + CHUNK));
          await write(Buffer.from("\r\n"));
        }
        await write(Buffer.from("--" + boundary + "--\r\n"));
      },
    });
    const result: BulkWriteResult = JSON.parse((await collect(response)).toString());
    if (!Array.isArray(result?.files) || !Array.isArray(result.errors)) throw invalidBatch();
    for (const file of result.files) {
      if (!sizes.has(file.path) || sizes.get(file.path) !== file.bytes) throw invalidBatch();
      sizes.delete(file.path);
    }
    if (sizes.size && !result.errors.length) throw invalidBatch();
    return result;
  }

  /** Watch a directory in real time. Refresh the listing after an overflow event. */
  async watchDir(path: string, onEvent: (event: FileEvent) => void | Promise<void>,
    { recursive = false, signal }: { recursive?: boolean; signal?: AbortSignal } = {}): Promise<FileWatch> {
    if (typeof onEvent !== "function" || typeof recursive !== "boolean") throw new SandboxError("Invalid watch arguments.");
    signal?.throwIfAborted();
    const response = await this.request("GET", "/files/watch", {
      query: { path: checkedPath(path), recursive: String(recursive) }, signal,
      headers: { Accept: "text/event-stream" },
    });
    if (!/^text\/event-stream(?:;|$)/i.test(response.headers["content-type"] ?? "")) {
      response.destroy();
      throw new SandboxError("Expected a file event stream.");
    }
    let stopped = false;
    const done = watchEvents(response, onEvent, () => stopped).catch(error => {
      if (!stopped) throw error;
    });
    void done.catch(() => {}); // waitForExit may be called later.
    return {
      async stop() { stopped = true; response.destroy(); },
      waitForExit() { return done; },
    };
  }
}

// Toolbox uses full paths (including a UTF-8 filename* fallback). Generic form
// parsers can strip the directory or reject filename*. Read the binary payload
// between complete MIME delimiters, never by splitting on an arbitrary substring.
function parseFiles(paths: string[], type: string, body: Buffer): BulkReadResult {
  const boundary = /^multipart\/form-data;\s*boundary=(?:"([^"]{1,70})"|([^\s;]{1,70}))$/i.exec(type);
  if (!boundary) throw invalidBatch();
  const marker = Buffer.from("--" + (boundary[1] ?? boundary[2]));
  const next = Buffer.concat([Buffer.from("\r\n"), marker]);
  const files: Record<string, Buffer> = {}, errors: Record<string, string> = {};
  let offset = 0, remaining = limit;
  for (;;) {
    if (!body.subarray(offset, offset + marker.length).equals(marker)) throw invalidBatch();
    offset += marker.length;
    if (body.toString("latin1", offset, offset + 2) === "--") {
      if (body.length > offset + 4 || !["", "\r\n"].includes(body.toString("latin1", offset + 2))) throw invalidBatch();
      break;
    }
    if (body.toString("latin1", offset, offset + 2) !== "\r\n") throw invalidBatch();
    const end = body.indexOf("\r\n\r\n", offset);
    if (end < 0 || end - offset > 32768) throw invalidBatch();
    const header = body.toString("latin1", offset + 2, end);
    const part = /^Content-Disposition:\s*form-data;\s*name="(file|error)";\s*filename="([^"\r\n]*)"(?:;\s*filename\*=UTF-8''([^\s;]+))?$/im.exec(header);
    if (!part) throw invalidBatch();
    const path = part[3] ? decodeURIComponent(part[3]) : part[2]!;
    if (!paths.includes(path) || errors[path] || (files[path] && part[1] !== "error")) throw invalidBatch();
    const start = end + 4;
    let pos = body.indexOf(next, start);
    while (pos >= 0 && !["\r\n", "--"].includes(body.toString("latin1", pos + next.length, pos + next.length + 2))) {
      pos = body.indexOf(next, pos + next.length);
    }
    if (pos < 0) throw invalidBatch();
    const data = body.subarray(start, pos);
    if (part[1] === "file") {
      if ((remaining -= data.length) < 0) throw new SandboxError("Batch download exceeds 16 MiB.");
      files[path] = Buffer.from(data);
    } else {
      if (data.length > 65536) throw invalidBatch();
      const problem = JSON.parse(data.toString());
      if (problem?.path !== path || typeof problem.message !== "string" || !problem.message) throw invalidBatch();
      delete files[path];
      errors[path] = problem.message;
    }
    offset = pos + 2;
  }
  if (Object.keys(files).length + Object.keys(errors).length !== paths.length) throw invalidBatch();
  return { files, errors };
}

async function watchEvents(response: IncomingMessage, emit: (event: FileEvent) => void | Promise<void>, stopped: () => boolean) {
  const decoder = new StringDecoder("utf8");
  let pending = "";
  for await (const chunk of response) {
    pending += decoder.write(chunk);
    let separator;
    while ((separator = /\r?\n\r?\n/.exec(pending))) {
      if (stopped()) return;
      if (separator.index > 65536) throw new SandboxError("File event too large.");
      const lines = pending.slice(0, separator.index).split(/\r?\n/);
      pending = pending.slice(separator.index + separator[0].length);
      const event = lines.find(line => line.startsWith("event:"))?.slice(6).trim();
      if (event === "overflow") await emit({ type: "overflow", dropped: true });
      else if (event === "error") throw new SandboxError("File watch failed.");
      else if (event === "fs") {
        const data = lines.filter(line => line.startsWith("data:")).map(line => line.slice(5)).join("\n");
        const change = JSON.parse(data);
        if (!["create", "write", "chmod", "rename", "remove"].includes(change?.type) ||
            typeof change.name !== "string" || !change.name || typeof change.isDir !== "boolean" || !Number.isSafeInteger(change.timestamp)) {
          throw new SandboxError("Invalid file event.");
        }
        await emit(change);
      }
    }
    if (pending.length > 65536) throw new SandboxError("File event too large.");
  }
  if (pending || decoder.end()) throw new SandboxError("Incomplete file event.");
}
