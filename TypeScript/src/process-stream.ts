import type { IncomingMessage } from "node:http";
import { setTimeout as delay } from "node:timers/promises";
import { SandboxError, VMPalNotRunning, type Client } from "./client.ts";
import { readFailure } from "./errors.ts";
import type { ProcessFrame, ProcessInfo } from "./process.ts";
import { logCursor } from "./process-io.ts";

export type ProcessLogEvent =
  | { type: "log"; cursor: string; frame: ProcessFrame }
  | { type: "warning"; cursor: string; message: string }
  | { type: "state"; cursor: string; state: ProcessInfo }
  | { type: "eof"; cursor: string };

function parseEvent(name: string, id: string, data: string, processID: string): ProcessLogEvent {
  let value;
  try {
    value = JSON.parse(data);
  } catch {
    throw new SandboxError("Invalid process log event.");
  }
  if (name === "error") throw new SandboxError(value?.message || "Process log stream failed.");
  const cursor = logCursor(value?.cursor);
  if (id !== cursor) throw new SandboxError("Invalid process log cursor.");
  switch (name) {
    case "log":
      if (BigInt(cursor) > 0n && typeof value.channel === "string" && value.channel &&
          typeof value.data === "string" && Number.isSafeInteger(value.timestamp)) {
        return { type: name, cursor, frame: value };
      }
      break;
    case "warning":
      if (typeof value.message === "string") return { type: name, cursor, message: value.message };
      break;
    case "state":
      if (value.id === processID && value.kind && value.state === "terminal") return { type: name, cursor, state: value };
      break;
    case "eof":
      return { type: name, cursor };
  }
  throw new SandboxError("Invalid process log event.");
}

async function* readEvents(response: IncomingMessage, processID: string): AsyncGenerator<ProcessLogEvent> {
  const limit = 1 << 20; // Allow for JSON escaping of a 64 KiB output frame.
  let pending = "", name = "", id = "", data = "";
  response.setEncoding("utf8");
  for await (const chunk of response) {
    const lines = (pending + chunk).split("\n");
    pending = lines.pop()!;
    if (pending.length > limit) throw new SandboxError("Process log event exceeds 1 MiB.");
    for (const raw of lines) {
      if (raw.length > limit) throw new SandboxError("Process log event exceeds 1 MiB.");
      const line = raw.endsWith("\r") ? raw.slice(0, -1) : raw;
      if (!line) {
        if (name || data) yield parseEvent(name, id, data, processID);
        name = id = data = "";
      } else if (line.startsWith("event:")) {
        name = line.slice(6).trim();
      } else if (line.startsWith("id:")) {
        id = line.slice(3).trim();
      } else if (line.startsWith("data:")) {
        data += line.slice(5) + "\n";
        if (data.length > limit) throw new SandboxError("Process log event exceeds 1 MiB.");
      }
    }
  }
}

/** @internal */
export async function* followProcess(client: Client, path: string, id: string, cursor: string,
  encoding: string, signal?: AbortSignal): AsyncGenerator<ProcessLogEvent> {
  if (!["text", "base64"].includes(encoding)) throw new SandboxError("Invalid log encoding.");
  let last = BigInt(logCursor(cursor));
  let stateSent = false;
  for (let attempt = 0; ; attempt++) {
    signal?.throwIfAborted();
    if (attempt) await delay(100 * attempt, undefined, { signal });
    let response;
    try {
      response = await client.open({ method: "GET", path: path + "/logs", headers: { Accept: "text/event-stream" },
        query: { follow: "true", cursor: String(last), encoding }, signal, timeout: 60_000 });
      const status = response.statusCode;
      if (status !== 200) throw await readFailure(response);
      if (response.headers["content-type"]?.split(";")[0]?.trim().toLowerCase() !== "text/event-stream") {
        throw new SandboxError("Expected a process log stream.");
      }
      for await (const event of readEvents(response, id)) {
        signal?.throwIfAborted();
        const n = BigInt(event.cursor);
        if ((event.type === "log" || event.type === "warning") && n <= last) continue;
        if (n < last) throw new SandboxError("Process log cursor moved backwards.");
        if (event.type === "state") {
          if (stateSent) continue;
          stateSent = true;
        }
        if (event.type === "eof") {
          if (!stateSent || n !== last) throw new SandboxError("Unexpected process stream end.");
          response.destroy();
          yield event;
          return;
        }
        // Starting at zero can silently skip expired frames.
        const before = event.type === "log" ? n - 1n : n;
        if (event.type !== "warning" && before > last) {
          yield { type: "warning", cursor: String(before), message: "Earlier output is no longer available." };
          signal?.throwIfAborted();
        }
        last = n;
        yield event;
      }
      throw new Error("Process log stream ended before EOF.");
    } catch (error) {
      signal?.throwIfAborted();
      if (error instanceof SandboxError && !(error instanceof VMPalNotRunning) &&
          (attempt === 2 || ![502, 503, 504].includes(error.status))) throw error;
      if (attempt === 2) {
        throw new SandboxError("The process log stream disconnected before EOF.", 0, { cause: error });
      }
    } finally {
      response?.destroy();
    }
  }
}
