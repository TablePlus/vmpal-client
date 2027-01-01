import type { IncomingMessage } from "node:http";

interface ErrorDetails extends ErrorOptions {
  code?: string;
  traceId?: string;
  retryAfter?: number;
}

/** Status is the HTTP status, or zero when the caller received no response. */
export class SandboxError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly traceId?: string;
  /** Retry-After in seconds, including an explicit zero. */
  readonly retryAfter?: number;

  constructor(message: string, status = 0, options?: ErrorDetails) {
    super(message, options);
    this.name = new.target.name;
    this.status = status;
    this.code = options?.code;
    this.traceId = options?.traceId;
    this.retryAfter = options?.retryAfter;
  }

  /** True only for a temporary refusal due to sandbox capacity. */
  get retryable(): boolean { return this instanceof CapacityError; }
}

export class BadRequestError extends SandboxError {}
export class AuthenticationError extends SandboxError {}
export class ForbiddenError extends SandboxError {}
export class NotFoundError extends SandboxError {}
export class ConflictError extends SandboxError {}
export class RequestTimeoutError extends SandboxError {}
export class RateLimitError extends SandboxError {}
export class CapacityError extends RateLimitError {}
export class ServiceUnavailableError extends SandboxError {}

const refusals = new Map<number, typeof SandboxError>([
  [400, BadRequestError], [401, AuthenticationError], [403, ForbiddenError], [404, NotFoundError],
  [408, RequestTimeoutError], [409, ConflictError], [422, BadRequestError], [429, RateLimitError],
  [503, ServiceUnavailableError], [504, RequestTimeoutError],
]);

function isCapacity(code: string | undefined, message: string, retryable: unknown): boolean {
  if (code !== "LIMIT_EXCEEDED" && code !== "SANDBOX_CAPACITY_EXHAUSTED") return false;
  if (retryable !== undefined) return retryable === true;
  // Earlier hosts also used LIMIT_EXCEEDED for permanent quotas.
  return code === "SANDBOX_CAPACITY_EXHAUSTED" ||
    message === "All sandbox slots are in use. Try again shortly." ||
    message === "No sandbox capacity became available in time. Try again shortly." ||
    message === "32 sandboxes run already, the most at once. Delete one first.";
}

function retryAfter(header?: string): number | undefined {
  if (!header) return undefined;
  const value = header.trim();
  if (/^[0-9]+$/.test(value)) return Math.min(Number(value), Number.MAX_SAFE_INTEGER);
  if (!/^[A-Za-z]{3}/.test(value)) return undefined;
  const date = Date.parse(value);
  return Number.isFinite(date) ? Math.max(0, (date - Date.now()) / 1000) : undefined;
}

/** @internal Preserve HTTP status even for a proxy's non-JSON error page. */
export function failure(response: IncomingMessage, body: Buffer): SandboxError {
  const status = response.statusCode ?? 0;
  let data: Record<string, unknown> = {};
  try {
    const value = JSON.parse(body.toString());
    if (value && typeof value === "object") data = value;
  } catch {}
  const message = typeof data.message === "string" && data.message ? data.message : `VMPal answered ${status}.`;
  const code = typeof data.code === "string" ? data.code : undefined;
  const traceId = typeof data.trace_id === "string" ? data.trace_id : undefined;
  const Class = status === 429 && isCapacity(code, message, data.retryable)
    ? CapacityError : refusals.get(status) ?? SandboxError;
  return new Class(message, status, { code, traceId, retryAfter: retryAfter(response.headers["retry-after"]) });
}

/** @internal Bound the refusal body for binary and streaming endpoints. */
export async function readFailure(response: IncomingMessage): Promise<SandboxError> {
  const chunks: Buffer[] = [];
  let length = 0;
  for await (const chunk of response) {
    length += chunk.length;
    if (length > (1 << 20)) return failure(response, Buffer.alloc(0));
    chunks.push(chunk);
  }
  return failure(response, Buffer.concat(chunks, length));
}
