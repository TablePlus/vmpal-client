import { type Client, SandboxError, type Query } from "./client.ts";
import { info } from "./fleet.ts";
import type { SandboxInfo } from "./sandbox.ts";

const creating = ["queued", "pending", "assigned", "booting"] as const;
const statuses = [...creating, "running", "pausing", "paused", "stopping", "stopped", "deleting", "deleted", "failed", "lost"] as const;
const sorts = ["created_at", "updated_at", "last_activity_at", "name", "cores", "memory_mib", "disk_mib"] as const;
export type SandboxStatus = typeof statuses[number] | "ready";

export interface WaitOptions {
  until?: SandboxStatus;
  /** Seconds. Defaults to 600 for wait and 25 for batchWait (maximum 60). */
  timeout?: number;
  signal?: AbortSignal;
}

export interface SearchOptions {
  q?: string;
  name?: string;
  status?: SandboxStatus | "creating" | readonly (SandboxStatus | "creating")[];
  classes?: "linux" | "vm" | readonly ("linux" | "vm")[];
  labels?: Record<string, string>;
  persistent?: boolean;
  sort?: typeof sorts[number];
  order?: "asc" | "desc";
  limit?: number;
  cursor?: string;
  signal?: AbortSignal;
}

export interface SearchPage {
  sandboxes: SandboxInfo[];
  nextCursor?: string;
  total: number;
  totalRelation: string;
}

type Page = { sandboxes: Parameters<typeof info>[0][]; next_cursor?: string | null; total: number; total_relation: string };

function target(until: SandboxStatus) {
  if (until === "ready") return "running";
  if (!statuses.includes(until)) throw new SandboxError("Unknown sandbox status.");
  return until;
}

function keyed(client: Client) {
  if (!client.keyed) throw new SandboxError("Sandbox queries require a Settings or Fleet client key.");
  return client;
}

function valid(id: string): boolean {
  return typeof id === "string" && /^[a-zA-Z0-9_-]+$/.test(id);
}

function items(page: Page): SandboxInfo[] {
  const seen = new Set<string>();
  return page.sandboxes.map(raw => {
    if (!valid(raw.id) || seen.has(raw.id)) throw new SandboxError("Invalid or repeated sandbox in response.");
    seen.add(raw.id);
    return info(raw);
  });
}

export async function wait(client: Client, path: string, id: string,
  { until = "ready", timeout = 600, signal }: WaitOptions = {}): Promise<SandboxInfo> {
  const wanted = target(until);
  if (!Number.isFinite(timeout) || timeout <= 0) throw new SandboxError("Timeout must be positive.");
  if (!client.keyed && wanted !== "running") throw new SandboxError("Waiting for other states requires a Settings or Fleet client key.");
  const end = Date.now() + timeout * 1000;
  for (;;) {
    signal?.throwIfAborted();
    const left = Math.ceil(end - Date.now());
    if (left <= 0) throw new SandboxError(`Timed out waiting for sandbox state ${until}.`);
    const options = { again: true, signal, timeoutMs: Math.min(35000, left) };
    const data = client.keyed
      ? info(await client.call("GET", path, { ...options, query: { wait: wanted, timeout_ms: Math.max(1, Math.min(left - 100, 25000)) } }))
      : await client.call<SandboxInfo>("GET", path, { ...options, wait: Math.min(25, Math.ceil(left / 1000)) });
    if (data.id !== id) throw new SandboxError("VMPal returned a different sandbox ID.");
    const status = data.status ?? (data.state === "ready" ? "running" : data.state);
    if (status === wanted) return data;
    if (status === "failed" || status === "deleted" || status === "lost" || (!client.keyed && data.state !== "creating")) {
      throw new SandboxError(data.error ?? data.endReason ?? `The sandbox is ${status}.`);
    }
  }
}

/** One poll. Return visible records in input order after any match, exit, missing ID or timeout. */
export async function batchWait(client: Client, ids: readonly string[],
  { until = "ready", timeout = 25, signal }: WaitOptions = {}): Promise<SandboxInfo[]> {
  if (!Number.isFinite(timeout) || timeout <= 0 || timeout > 60) throw new SandboxError("Batch wait timeout must be positive and at most 60 seconds.");
  if (!Array.isArray(ids) || !ids.length || ids.length > 200) throw new SandboxError("Provide 1 to 200 sandbox IDs.");
  const index = new Map(ids.map((id, i) => [id, i]));
  if (ids.some(id => !valid(id)) || index.size !== ids.length) throw new SandboxError("Invalid or repeated sandbox ID.");
  const query = { wait: target(until), timeout_ms: Math.ceil(timeout * 1000), ids: ids.join(",") };
  const result = items(await keyed(client).call<Page>("GET", "/sandboxes/batch-wait", { query, signal, again: true, timeoutMs: query.timeout_ms + 10000, idleTimeoutMs: query.timeout_ms + 10000 }));
  if (result.some(item => !index.has(item.id))) throw new SandboxError("VMPal returned an unexpected sandbox ID.");
  return result.sort((a, b) => index.get(a.id)! - index.get(b.id)!);
}

function searchQuery({ q, name, status = [], classes = [], labels, persistent, sort, order,
  limit = 100, cursor }: SearchOptions): Query {
  if (cursor !== undefined && typeof cursor !== "string") throw new SandboxError("Invalid search cursor.");
  if (!Number.isInteger(limit) || limit < 1 || limit > 200) throw new SandboxError("Limit must be from 1 to 200.");
  if ((order && order !== "asc" && order !== "desc") || (sort && !sorts.includes(sort))) throw new SandboxError("Invalid sandbox sort field or order.");
  const query: Query = { limit };
  for (const [key, value] of Object.entries({ q, name, sort, order, cursor })) if (value) query[key] = value;
  const states = (typeof status === "string" ? [status] : status).flatMap(s => s === "creating" ? [...creating] : [target(s)]);
  if (states.length) query.status = states.join(",");
  const kinds = typeof classes === "string" ? [classes] : classes;
  if (kinds.some(c => c !== "linux" && c !== "vm")) throw new SandboxError("Class must be linux or vm.");
  if (kinds.length) query.class = kinds.join(",");
  if (labels !== undefined) {
    if (!labels || typeof labels !== "object" || Array.isArray(labels) || Object.values(labels).some(v => typeof v !== "string")) {
      throw new SandboxError("Labels must map strings to strings.");
    }
    query.labels = JSON.stringify(labels);
  }
  if (persistent !== undefined) {
    if (typeof persistent !== "boolean") throw new SandboxError("Persistent must be a boolean.");
    query.persistent = String(persistent);
  }
  return query;
}

async function searchPage(client: Client, query: Query, signal?: AbortSignal): Promise<SearchPage> {
  const page = await client.call<Page>("GET", "/sandboxes/search", { query, signal, again: true });
  if (page.next_cursor != null && typeof page.next_cursor !== "string") throw new SandboxError("Invalid search cursor.");
  return { sandboxes: items(page), nextCursor: page.next_cursor ?? undefined, total: page.total, totalRelation: page.total_relation };
}

/** Fetch one matching page. Use nextCursor with the same filters to continue. */
export async function search(client: Client, options: SearchOptions = {}): Promise<SearchPage> {
  const query = searchQuery(options);
  return searchPage(keyed(client), query, options.signal);
}

async function* all(client: Client, query: Query, signal?: AbortSignal): AsyncGenerator<SandboxInfo> {
  const seen = new Set([query.cursor]);
  for (;;) {
    signal?.throwIfAborted();
    const page = await searchPage(client, query, signal);
    if (page.nextCursor && seen.has(page.nextCursor)) throw new SandboxError("Repeated search cursor.");
    for (const item of page.sandboxes) {
      signal?.throwIfAborted();
      yield item;
    }
    if (!page.nextCursor) return;
    seen.add(page.nextCursor);
    query = { ...query, cursor: page.nextCursor };
  }
}

/** Fetch pages only as needed. Limit is the page size. Break to stop early. */
export function searchAll(client: Client, options: SearchOptions = {}): AsyncGenerator<SandboxInfo> {
  const query = searchQuery(options);
  return all(keyed(client), query, options.signal);
}

/** Find all exact, case-sensitive matches except deleting and deleted sandboxes. */
export async function findByName(client: Client, name: string, { signal }: { signal?: AbortSignal } = {}): Promise<SandboxInfo[]> {
  if (typeof name !== "string" || !name.trim()) throw new SandboxError("Specify a non-blank sandbox name.");
  const matches: SandboxInfo[] = [];
  for await (const item of searchAll(client, { name, signal })) {
    if (item.name === name && item.state !== "deleted" && item.status !== "deleting" && item.status !== "deleted") {
      matches.push(item);
    }
  }
  return matches;
}
