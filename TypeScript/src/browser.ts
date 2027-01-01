import { setTimeout as sleep } from "node:timers/promises";
import { type Client, SandboxError } from "./client.ts";
import { browserLink, browserPost, cancelHandoff, type LiveView } from "./policy.ts";

export interface WebTerminalOptions {
  /** Whole seconds from 1 to 3600. Default 600. */
  ttlSeconds?: number;
}

export interface HandoffOptions {
  /** Deliver the temporary link privately. Throwing or rejecting cancels the handoff. */
  onLink: (link: LiveView) => void | Promise<void>;
  /** Whole seconds from 1 to 3600. Default 600. */
  timeoutSeconds?: number;
  signal?: AbortSignal;
}

export async function webTerminal(client: Client, path: string, toolbox: boolean, options: WebTerminalOptions = {}) {
  if (!toolbox) throw new SandboxError("Use a Linux image with a Settings or Fleet key.");
  if (!options || typeof options !== "object" || Array.isArray(options) || Object.keys(options).some(k => k !== "ttlSeconds")) {
    throw new SandboxError("Specify only ttlSeconds for Web Terminal.");
  }
  const { ttlSeconds = 600 } = options;
  return (await browserLink(client, path, ttlSeconds, false)).link;
}

export async function requestHandoff(client: Client, path: string, options: HandoffOptions): Promise<void> {
  if (!options || typeof options.onLink !== "function" ||
      Object.keys(options).some(k => !["onLink", "timeoutSeconds", "signal"].includes(k))) {
    throw new SandboxError("Supply onLink to deliver the handoff link privately.");
  }
  const { onLink, timeoutSeconds = 600, signal: cancel } = options;
  if (!Number.isInteger(timeoutSeconds) || timeoutSeconds < 1 || timeoutSeconds > 3600) {
    throw new SandboxError("Use a timeout of 1–3600 whole seconds.");
  }
  const timeout = AbortSignal.timeout(timeoutSeconds * 1000);
  const pending = cancel ? AbortSignal.any([cancel, timeout]) : timeout;
  pending.throwIfAborted();
  const { link, session } = await browserLink(client, path, timeoutSeconds, true, pending);
  const endpoint = path + "/handoff/" + session + "/";
  let completed = false;
  try {
    const expiry = AbortSignal.timeout(Math.max(0, Date.parse(link.expiresAt) - Date.now()));
    const signal = AbortSignal.any([pending, expiry]);
    signal.throwIfAborted();
    await new Promise<void>((resolve, reject) => {
      const abort = () => reject(signal.reason);
      signal.addEventListener("abort", abort, { once: true });
      Promise.resolve(onLink(link)).then(resolve, reject).finally(() => signal.removeEventListener("abort", abort));
    });
    for (;;) {
      signal.throwIfAborted();
      const result = await browserPost(client, endpoint + "status", undefined, signal);
      signal.throwIfAborted();
      if (result?.state === "returned") { completed = true; return; }
      if (result?.state !== "waiting" && result?.state !== "controlling") {
        throw new SandboxError("Handoff ended without a confirmed return.");
      }
      await sleep(500, undefined, { signal });
    }
  } finally {
    if (!completed) await cancelHandoff(client, path, session);
  }
}
