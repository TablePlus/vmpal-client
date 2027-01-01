import { setTimeout as delay } from "node:timers/promises";
import { SandboxError, type Client } from "./client.ts";

export interface LogPage {
  frames: { channel: string; data: string; cursor: string; timestamp: number }[];
  nextCursor: string;
  firstAvailableCursor: string;
  truncatedHead?: boolean;
  eof: boolean;
}

export function processTimeout(seconds: number): number {
  if (!Number.isFinite(seconds) || seconds < 0 || seconds > 9_223_372_036) {
    throw new SandboxError("Use a non-negative process timeout in seconds.");
  }
  return Math.ceil(seconds * 1000);
}

// A toolbox log is a ring. An expired cursor resumes at the oldest frame
// available, with a gap reported exactly once.
export async function nextToolboxLogs(client: Client, path: string, cursor: string, encoding: "base64" | "text",
                                      signal?: AbortSignal, options?: { wait: boolean; limit?: number }): Promise<LogPage> {
  let after = cursor;
  for (;;) {
    signal?.throwIfAborted();
    let page: LogPage;
    try {
      const query = { cursor: after, encoding, ...(options?.limit ? { limit: options.limit } : {}) };
      page = await client.call<LogPage>("GET", path + "/logs", { query, again: true, signal });
    } catch (error) {
      if (!(error instanceof SandboxError && error.status === 409 && after !== "0")) throw error;
      after = "0";
      continue;
    }
    if (!Array.isArray(page.frames) || typeof page.eof !== "boolean") throw new SandboxError("Invalid toolbox log page.");
    if (options?.wait === false || page.frames.length || page.eof) {
      if (BigInt(logCursor(page.nextCursor)) < BigInt(cursor) ||
          (page.frames.length && BigInt(page.nextCursor) === BigInt(cursor))) {
        throw new SandboxError("Invalid toolbox log cursor.");
      }
      if (after === "0" && cursor !== "0") page.truncatedHead = true;
      else if (options?.wait !== false) page.truncatedHead = after === "0" && !!page.truncatedHead;
      return page;
    }
    await delay(100, undefined, { signal });
  }
}

export function logCursor(value: string): string {
  if (typeof value !== "string" || !/^\d{1,19}$/.test(value) || BigInt(value) >= 2n ** 63n) {
    throw new SandboxError("Invalid process log cursor.");
  }
  return value;
}

export async function writeStdin(client: Client, path: string, data: Uint8Array | string): Promise<void> {
  const bytes = typeof data === "string" ? Buffer.from(data) : Buffer.from(data.buffer, data.byteOffset, data.byteLength);
  await client.call("POST", path + "/stdin", { body: { encoding: "base64", data: bytes.toString("base64") } });
}
