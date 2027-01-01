import { type Client, SandboxError, type Query } from "./client.ts";
import { toolbox as toolboxPath } from "./fleet.ts";

export interface APIKeyInfo {
  id: string;
  name: string;
  keyPrefix: string;
  keySuffix: string;
  projectId: string;
  projectPermissions: string[];
  createdAt: string;
  expiresAt: string | null;
  lastUsedAt?: string;
  context: { projectName: string; orgId: string; orgName: string };
}

export interface AccessTokenOptions {
  /** Seconds from 1 to 86400. Default 3600. */
  ttlSeconds?: number;
  /** Omit for all operations. Pass [] for none. */
  operations?: readonly string[];
  /** Omit for all ports. Pass [] for none. */
  ports?: readonly number[];
}

export interface AccessToken {
  /** Bearer credential. Non-enumerable to avoid logging it by accident. */
  readonly accessToken: string;
  tokenType: string;
  expiresAt: string;
  operations: string[];
  ports: number[] | null;
}

export interface MCPEndpointOptions {
  /** Whole seconds from 1 to 3600. Default 3600. */
  ttlSeconds?: number;
  /** Defaults to both applicable groups. Use desktop:view alone for observation. */
  operations?: readonly ("toolbox:exec" | "toolbox:fs" | "desktop:view" | "desktop:input")[];
}

export interface MCPEndpoint {
  readonly url: string;
  /** Sensitive. Non-enumerable so serializing the endpoint omits the bearer. */
  readonly headers: Record<string, string>;
  readonly expiresAt: string;
  readonly recommendedTimeoutSeconds: number;
}

export interface LiveViewOptions {
  /** Whole seconds from 1 to 3600. Default 600. */
  ttlSeconds?: number;
  /** Allow pointer and keyboard input. Default false. */
  control?: boolean;
}

export interface LiveView {
  /** Private bearer link. Non-enumerable to keep it out of logs. */
  readonly url: string;
  readonly expiresAt: string;
}

export interface NetworkPolicy {
  blockAll: boolean;
  allowDomains?: readonly string[];
  allowCidrs?: readonly string[];
}

export interface RevisionOptions {
  /** Quoted ETag from the most recent read of this resource. */
  ifMatch: string;
}

interface Revision {
  etag: string;
  desiredRevision: number;
  appliedRevision: number;
  status: string;
}

export interface NetworkPolicyState extends Revision {
  desired: NetworkPolicy | null;
  applied: NetworkPolicy | null;
}

export interface SecretBinding {
  name: string;
  env?: string;
}

export interface SecretBindings extends Revision {
  secrets: string[];
  bindings: SecretBinding[];
}

export interface ProjectSecretOptions {
  allowedDomains: readonly string[];
  description?: string;
}

export interface ProjectSecret extends ProjectSecretOptions {
  name: string;
  kind: string;
  createdAt: string;
  updatedAt: string;
}

function checkName(value: string): string {
  if (typeof value !== "string" || !/^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(value)) {
    throw new SandboxError("Use an environment variable name for the secret.");
  }
  return value;
}

function local(client: Client): Client {
  if (!client.localSettings) throw new SandboxError("Use the local Settings URL with a numeric loopback address and its client key.");
  return client;
}

function checkedTag(tag?: string): string {
  if (typeof tag !== "string" || !/^"[\x21\x23-\x7e]+"$/.test(tag)) {
    throw new SandboxError("Read the resource first and supply its quoted ETag.");
  }
  return tag;
}

// Responses to credential requests can echo a submitted value. Keep only
// the HTTP status on failures. Never replay a conditional write or rotation.
async function request(client: Client, method: string, path: string, body?: unknown,
                       ifMatch?: string, query?: Query, signal?: AbortSignal): Promise<{ data: any; etag?: string }> {
  if (!client.keyed) throw new SandboxError("Use a Settings or Fleet client key.");
  let etag: string | undefined;
  try {
    const data = await client.call(method, path, { body, query, ifMatch, signal, onETag: tag => { etag = tag; } });
    return { data, etag };
  } catch (error) {
    signal?.throwIfAborted();
    const status = error instanceof SandboxError ? error.status : 0;
    throw new SandboxError(status === 412 ? "Revision changed. Read the resource again." :
      "VMPal credential or policy request failed" + (status ? " (HTTP " + status + ")." : "."), status);
  }
}

function linux(toolbox: boolean): void {
  if (!toolbox) throw new SandboxError("Use a Linux image with a Settings or Fleet key.");
}

export async function currentApiKey(client: Client): Promise<APIKeyInfo> {
  const { data: d } = await request(client, "GET", "/api-keys/current");
  return {
    id: d.id, name: d.name, keyPrefix: d.key_prefix, keySuffix: d.key_suffix, projectId: d.project_id,
    projectPermissions: d.project_permissions, createdAt: d.created_at, expiresAt: d.expires_at, lastUsedAt: d.last_used_at,
    context: { projectName: d.context.project_name, orgId: d.context.org_id, orgName: d.context.org_name },
  };
}

export async function createAccessToken(client: Client, path: string, toolbox: boolean,
                                        options: AccessTokenOptions = {}): Promise<AccessToken> {
  linux(toolbox);
  const { ttlSeconds, operations, ports } = options;
  if (Object.keys(options).some(k => !["ttlSeconds", "operations", "ports"].includes(k)) ||
      (ttlSeconds !== undefined && (!Number.isInteger(ttlSeconds) || ttlSeconds < 1 || ttlSeconds > 86400)) ||
      (operations !== undefined && (!Array.isArray(operations) || operations.some(op => typeof op !== "string"))) ||
      (ports !== undefined && (!Array.isArray(ports) || ports.length > 128 || ports.some(p => !Number.isInteger(p) || p < 1 || p > 65535)))) {
    throw new SandboxError("Specify ttlSeconds (1–86400), operations and ports (1–65535).");
  }
  const { data: d } = await request(client, "POST", path + "/access-token", { ttl_seconds: ttlSeconds, operations, ports });
  return accessTokenFromResponse(d);
}

function accessTokenFromResponse(d: any): AccessToken {
  if (typeof d?.access_token !== "string" || !d.access_token) throw new SandboxError("VMPal returned no access token.");
  const result = { tokenType: d.token_type, expiresAt: d.expires_at, operations: d.operations, ports: d.ports };
  return Object.defineProperty(result, "accessToken", { get: () => d.access_token }) as AccessToken;
}

function desktopID(client: Client, path: string): string {
  const match = /^\/sandboxes\/(vm_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|[a-f0-9]{12})$/i.exec(path);
  if (!match || !client.keyed || !client.apiURL) throw new SandboxError("Use a Linux desktop or VM clone with a Settings or Fleet key.");
  const { protocol, hostname } = new URL(client.apiURL);
  const loopback = hostname === "localhost" || hostname === "[::1]" || /^127(?:\.\d+){3}$/.test(hostname);
  if ((protocol !== "https:" && !loopback) || /[?#]/.test(client.apiURL)) {
    throw new SandboxError("Use HTTPS or loopback HTTP for desktop access.");
  }
  return match[1]!;
}

async function scopedToken(client: Client, path: string, toolbox: boolean, ttlSeconds: number, ops: string[]) {
  if (!Number.isInteger(ttlSeconds) || ttlSeconds < 1 || ttlSeconds > 3600) {
    throw new SandboxError("Token TTL must be 1–3600 whole seconds.");
  }
  const grant = toolbox
    ? await createAccessToken(client, path, true, { ttlSeconds, operations: ops, ports: [] })
    : accessTokenFromResponse((await request(client, "POST", path + "/desktop-token", { ttl_seconds: ttlSeconds, operations: ops })).data);
  return validateScopedToken(client, grant, ttlSeconds, ops);
}

function validateScopedToken(client: Client, grant: AccessToken, ttlSeconds: number, ops: string[]) {
  const { accessToken, expiresAt } = grant;
  const expiry = typeof expiresAt === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/.test(expiresAt)
    ? Date.parse(expiresAt) : NaN;
  const now = Date.now();
  if (grant.tokenType !== "Bearer" || !/^vmpal_sb_[a-zA-Z0-9_.-]+$/.test(accessToken) || client.isClientKey(accessToken) ||
      !Array.isArray(grant.ports) || grant.ports.length !== 0 || !(expiry > now && expiry <= now + ttlSeconds * 1000) ||
      !Array.isArray(grant.operations) || grant.operations.length !== ops.length || !ops.every(op => grant.operations.includes(op))) {
    throw new SandboxError("Invalid VMPal token grant.");
  }
  return grant;
}

export async function browserPost(client: Client, path: string, body?: unknown, signal?: AbortSignal) {
  return (await request(client, "POST", path, body, undefined, undefined, signal)).data;
}

export async function browserLink(client: Client, path: string, ttlSeconds: number, handoff: boolean, signal?: AbortSignal) {
  const id = desktopID(client, path);
  if (!Number.isInteger(ttlSeconds) || ttlSeconds < 1 || ttlSeconds > 3600) {
    throw new SandboxError("Use a link lifetime of 1–3600 whole seconds.");
  }
  const route = handoff ? "/handoff" : "/terminal-token";
  const ops = handoff ? ["live:view", "live:control", "live:handoff"] : ["terminal:pty"];
  const data = await browserPost(client, path + route, { ttl_seconds: ttlSeconds }, signal);
  const session = data?.session_id;
  if (handoff && (typeof session !== "string" || !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(session))) {
    throw new SandboxError("Invalid VMPal handoff session.");
  }
  try {
    const { accessToken, expiresAt } = validateScopedToken(client, accessTokenFromResponse(data), ttlSeconds, ops);
    const url = client.apiURL + (handoff ? "/live#" : "/terminal#") + id + "/" + accessToken;
    return { link: privateLink(url, expiresAt), session };
  } catch (error) {
    if (handoff) await cancelHandoff(client, path, session);
    throw error;
  }
}

export async function cancelHandoff(client: Client, path: string, session: string) {
  await browserPost(client, path + "/handoff/" + session + "/cancel", undefined, AbortSignal.timeout(3000)).catch(() => {});
}

function privateLink(url: string, expiresAt: string): LiveView {
  return Object.freeze(Object.defineProperty({ expiresAt }, "url", { get: () => url })) as LiveView;
}

export async function mcpEndpoint(client: Client, path: string, toolbox: boolean,
                                  options: MCPEndpointOptions = {}): Promise<MCPEndpoint> {
  if (!toolbox) desktopID(client, path);
  const base = client.apiURL;
  if (!client.keyed || !base) throw new SandboxError("Use a Settings or Fleet client key.");
  if (!options || typeof options !== "object" || Array.isArray(options) ||
      Object.keys(options).some(k => k !== "ttlSeconds" && k !== "operations")) {
    throw new SandboxError("Specify only ttlSeconds and operations for MCP.");
  }
  const { ttlSeconds = 3600, operations = toolbox ? ["toolbox:exec", "toolbox:fs"] : ["desktop:view", "desktop:input"] } = options;
  const ops = Array.isArray(operations) ? Array.from(operations) : [];
  if (toolbox && ops[0] === "desktop:view") {
    desktopID(client, path);
    toolbox = false;
  }
  if (toolbox) {
    if (!ops.length || ops.some(op => op !== "toolbox:exec" && op !== "toolbox:fs") || new Set(ops).size !== ops.length) {
      throw new SandboxError("Choose toolbox:exec, toolbox:fs or both for MCP.");
    }
  } else if (ops[0] !== "desktop:view" || ops.length > 2 || (ops.length === 2 && ops[1] !== "desktop:input")) {
    throw new SandboxError("Choose desktop:view, optionally followed by desktop:input.");
  }
  const { accessToken, expiresAt } = await scopedToken(client, path, toolbox, ttlSeconds, ops);
  const endpoint = { url: base + toolboxPath(path) + "/mcp", expiresAt, recommendedTimeoutSeconds: 660 };
  return Object.freeze(Object.defineProperty(endpoint, "headers", {
    get: () => ({ Authorization: "Bearer " + accessToken }),
  })) as MCPEndpoint;
}

export async function liveView(client: Client, path: string, toolbox: boolean, options: LiveViewOptions = {}): Promise<LiveView> {
  const id = desktopID(client, path);
  if (!options || typeof options !== "object" || Array.isArray(options) ||
      Object.keys(options).some(k => k !== "ttlSeconds" && k !== "control")) {
    throw new SandboxError("Specify only ttlSeconds and control for Live View.");
  }
  const { ttlSeconds = 600, control = false } = options;
  if (typeof control !== "boolean") throw new SandboxError("Set control to true or false.");
  const ops = control ? ["live:view", "live:control"] : ["live:view"];
  const { accessToken, expiresAt } = await scopedToken(client, path, false, ttlSeconds, ops);
  const url = client.apiURL + "/live#" + id + "/" + accessToken;
  return privateLink(url, expiresAt);
}

export async function rotateSigningKey(client: Client, path: string, toolbox: boolean): Promise<void> {
  if (!toolbox) desktopID(client, path);
  await request(client, "POST", path + "/signing-key/rotate");
}

async function revision(client: Client, path: string, toolbox: boolean, body?: unknown, options?: RevisionOptions) {
  linux(toolbox);
  const { data, etag } = body === undefined ? await request(client, "GET", path)
    : await request(client, "PUT", path, body, checkedTag(options?.ifMatch));
  const state = { etag: checkedTag(etag), desiredRevision: data.desired_revision,
    appliedRevision: data.applied_revision, status: data.status };
  return { data, state };
}

function rules(spec: any): NetworkPolicy | null {
  if (spec == null) return null;
  return { blockAll: spec.block_all, allowDomains: spec.allow_domains ?? undefined, allowCidrs: spec.allow_cidrs };
}

async function network(client: Client, path: string, toolbox: boolean, body?: unknown, opts?: RevisionOptions): Promise<NetworkPolicyState> {
  const { data, state } = await revision(client, path + "/network-policy", toolbox, body, opts);
  return { ...state, desired: rules(data.desired), applied: rules(data.applied) };
}

export function getNetworkPolicy(client: Client, path: string, toolbox: boolean) {
  return network(client, path, toolbox);
}

export async function updateNetworkPolicy(client: Client, path: string, toolbox: boolean, spec: NetworkPolicy, opts: RevisionOptions) {
  if (typeof spec?.blockAll !== "boolean" || Object.keys(spec).some(k => !["blockAll", "allowDomains", "allowCidrs"].includes(k))) {
    throw new SandboxError("Specify blockAll and optional allowDomains and allowCidrs.");
  }
  return network(client, path, toolbox, { block_all: spec.blockAll, allow_domains: spec.allowDomains, allow_cidrs: spec.allowCidrs }, opts);
}

export function resetNetworkPolicy(client: Client, path: string, toolbox: boolean, opts: RevisionOptions) {
  return network(client, path, toolbox, null, opts);
}

async function bindings(client: Client, path: string, toolbox: boolean, body?: unknown, opts?: RevisionOptions): Promise<SecretBindings> {
  const { data, state } = await revision(client, path + "/secrets", toolbox, body, opts);
  return { ...state, secrets: data.secrets, bindings: data.bindings.map(({ name, env }: SecretBinding) => ({ name, env })) };
}

export function getSecrets(client: Client, path: string, toolbox: boolean) {
  return bindings(client, path, toolbox);
}

export async function replaceSecrets(client: Client, path: string, toolbox: boolean,
                                     names: readonly (string | SecretBinding)[], opts: RevisionOptions) {
  if (!Array.isArray(names)) throw new SandboxError("Use a list of secret names or [] to detach all.");
  const secrets = names.map(ref => typeof ref === "string" ? checkName(ref) :
    { name: checkName(ref?.name), env: ref.env === undefined ? undefined : checkName(ref.env) });
  return bindings(client, path, toolbox, { secrets }, opts);
}

function metadata(d: any): ProjectSecret {
  return { name: d.name, kind: d.kind, allowedDomains: d.allowed_domains, description: d.description,
    createdAt: d.created_at, updatedAt: d.updated_at };
}

export async function listProjectSecrets(client: Client): Promise<ProjectSecret[]> {
  local(client);
  const result: ProjectSecret[] = [];
  let cursor = "";
  for (;;) {
    const { data } = await request(client, "GET", "/secrets", undefined, undefined, cursor ? { cursor } : {});
    result.push(...data.secrets.map(metadata));
    if (data.next_cursor == null) return result;
    if (checkName(data.next_cursor) <= cursor) throw new SandboxError("Invalid secret cursor.");
    cursor = data.next_cursor;
  }
}

export async function getProjectSecret(client: Client, name: string): Promise<ProjectSecret> {
  return metadata((await request(local(client), "GET", "/secrets/" + checkName(name))).data);
}

export async function setProjectSecret(client: Client, name: string, value: string, options: ProjectSecretOptions): Promise<ProjectSecret> {
  const { allowedDomains, description } = options ?? {};
  if (typeof value !== "string" || !value || /[\0\r\n\uD800-\uDFFF]/u.test(value) || Buffer.byteLength(value) > 16384 ||
      !Array.isArray(allowedDomains) || !allowedDomains.length || allowedDomains.some(d => typeof d !== "string" || !d || d.includes("*"))) {
    throw new SandboxError("Provide a single-line secret and at least one exact HTTPS domain.");
  }
  return metadata((await request(local(client), "PUT", "/secrets/" + checkName(name),
    { value, allowed_domains: allowedDomains, description })).data);
}

export async function deleteProjectSecret(client: Client, name: string): Promise<void> {
  await request(local(client), "DELETE", "/secrets/" + checkName(name));
}
