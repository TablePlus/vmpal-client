import { Client, SandboxError } from "./client.ts";
import { validID } from "./fleet.ts";

export interface RecordingOptions {
  /** 1 to 12 frames per second, default 5. */
  fps?: number;
  /** 1 to 600 seconds, default 600. */
  maxSeconds?: number;
  /** Show the pointer sent to the guest, default true. */
  cursor?: boolean;
}

export interface Recording {
  id: string;
  state: "recording" | "ready" | "failed";
  startedAt: string;
  durationMs: number;
  bytes: number;
  fps: number;
  error?: string;
}

function recordingID(id: string): string {
  if (typeof id !== "string" || !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(id)) {
    throw new SandboxError("Invalid recording ID.");
  }
  return id;
}

function validFPS(value: number): boolean {
  return Number.isInteger(value) && value >= 1 && value <= 12;
}

function metadata(item: Recording, id?: string): Recording {
  if (!item || (id && item.id !== id) || !["recording", "ready", "failed"].includes(item.state) ||
      !validFPS(item.fps) || typeof item.startedAt !== "string" || !Number.isFinite(Date.parse(item.startedAt)) ||
      !Number.isSafeInteger(item.durationMs) || item.durationMs < 0 ||
      !Number.isSafeInteger(item.bytes) || item.bytes < 0 || item.bytes > (32 << 20) ||
      (item.error !== undefined && typeof item.error !== "string")) {
    throw new SandboxError("Invalid screen recording response.");
  }
  recordingID(item.id);
  return item;
}

/** Manage MP4 videos on one VM clone. Download them before deleting the sandbox. */
export class Recordings {
  readonly #client: Client;
  readonly #base?: string;

  constructor(sandboxID: string, client = new Client()) {
    this.#client = client;
    if (validID(sandboxID).startsWith("vm_")) {
      this.#base = "/sandboxes/" + encodeURIComponent(sandboxID) + "/recordings";
    }
  }

  #path(): string {
    if (!this.#base) throw new SandboxError("Screen recording requires a VM clone. Use Sandbox.createFromVM().");
    return this.#base;
  }

  #recording(id: string): string {
    return this.#path() + "/" + recordingID(id);
  }

  /** Start one recording. The host also stops it at the time or size limit. */
  async start({ fps, maxSeconds, cursor }: RecordingOptions = {}): Promise<Recording> {
    if (fps !== undefined && !validFPS(fps)) throw new SandboxError("Use an integer fps from 1 to 12.");
    if (maxSeconds !== undefined && (!Number.isInteger(maxSeconds) || maxSeconds < 1 || maxSeconds > 600)) {
      throw new SandboxError("Use an integer maxSeconds from 1 to 600.");
    }
    if (cursor !== undefined && typeof cursor !== "boolean") throw new SandboxError("cursor must be a boolean.");
    return metadata(await this.#client.call("POST", this.#path() + "/start", { body: { fps, maxSeconds, cursor } }));
  }

  async list(): Promise<Recording[]> {
    const result = await this.#client.call<{recordings: Recording[]}>("GET", this.#path());
    if (!Array.isArray(result?.recordings)) throw new SandboxError("Invalid recordings list.");
    const recordings = result.recordings.map(item => metadata(item));
    if (new Set(recordings.map(item => item.id)).size !== recordings.length) throw new SandboxError("Duplicate recording ID.");
    return recordings;
  }

  async get(id: string): Promise<Recording> {
    return metadata(await this.#client.call("GET", this.#recording(id)), id);
  }

  /** Stop a recording, or return its final state if it already finished. */
  async stop(id: string): Promise<Recording> {
    return metadata(await this.#client.call("POST", this.#recording(id) + "/stop", { body: {} }), id);
  }

  /** Download up to 32 MiB of MP4 video for a ready recording. */
  async download(id: string): Promise<Buffer> {
    const video = await this.#client.call<Buffer>("GET", this.#recording(id) + "/download", { raw: "video", idleTimeoutMs: 85000 });
    if (video.length < 12 || video.toString("latin1", 4, 8) !== "ftyp") throw new SandboxError("Invalid MP4 recording.");
    return video;
  }

  async delete(id: string): Promise<void> {
    const result = await this.#client.call<{ok: boolean}>("DELETE", this.#recording(id));
    if (result?.ok !== true) throw new SandboxError("Invalid recording delete response.");
  }
}
