import { SandboxError, type Client } from "./client.ts";
import { absolute, toolbox, validID } from "./fleet.ts";
import { nextToolboxLogs, processTimeout } from "./process-io.ts";

export type CodeLanguage = "python" | "javascript" | "typescript";

export interface CodeSessionOptions {
  /** Defaults to Python. The image must include the selected runtime. */
  language?: CodeLanguage;
  cwd?: string;
  env?: Record<string, string>;
}

export interface CodeSession {
  id: string;
  kernel: CodeLanguage;
  cwd: string;
  active: boolean;
  createdAt: string;
  kernelProcessId: string;
  processIds: string[];
}

export interface CodeOptions extends CodeSessionOptions {
  /** Create a fresh interpreter for this run and delete it afterwards. Incompatible with sessionId. */
  isolated?: boolean;
  /** Use this interpreter's language and state instead of the shared interpreter. */
  sessionId?: string;
  /** Seconds before the toolbox interrupts the run. Defaults to 600. */
  timeout?: number;
}

export interface CodeOutput {
  channel: "display" | "execute_result";
  /** MIME bundle. For example, text/plain is a string and image/png is base64. */
  data: Record<string, unknown>;
}

export interface CodeError {
  ename: string;
  evalue: string;
  traceback: string[];
}

/** Guest errors are returned here. Transport and API errors reject the call. */
export interface CodeResult {
  ok: boolean;
  exitCode: number | null;
  reason: string;
  signal: string | null;
  sessionId: string;
  stdout: string;
  stderr: string;
  outputs: CodeOutput[];
  errors: CodeError[];
  truncated: boolean;
}

function base(path: string, enabled: boolean): string {
  if (!enabled) throw new SandboxError("Code execution requires a Linux image and a VMPal Settings or Fleet client key.");
  return toolbox(path);
}

function language(name?: CodeLanguage): CodeLanguage {
  if (name === undefined) return "python";
  if (!["python", "javascript", "typescript"].includes(name)) {
    throw new SandboxError("language must be python, javascript or typescript.");
  }
  return name;
}

export async function createCodeSession(client: Client, path: string, enabled: boolean,
                                        options: CodeSessionOptions = {}): Promise<CodeSession> {
  const route = base(path, enabled) + "/sessions";
  const { cwd, env } = options;
  const body = { kernel: language(options.language), cwd: cwd === undefined ? undefined : absolute(cwd), env };
  const session = await client.call<CodeSession>("POST", route, { body });
  validID(session.id);
  return session;
}

export async function listCodeSessions(client: Client, path: string, enabled: boolean): Promise<CodeSession[]> {
  const route = base(path, enabled) + "/sessions";
  const reply = await client.call<{ items: CodeSession[] }>("GET", route, { again: true });
  return reply.items;
}

export async function deleteCodeSession(client: Client, path: string, enabled: boolean, id: string): Promise<void> {
  const route = base(path, enabled) + "/sessions/" + encodeURIComponent(validID(id));
  await client.call("DELETE", route);
}

function event(text: string): Record<string, unknown> {
  try {
    const value = JSON.parse(text);
    if (value && typeof value === "object" && !Array.isArray(value)) return value;
  } catch {
    // Never include kernel output in a protocol error.
  }
  throw new SandboxError("Invalid interpreter event.");
}

async function collect(client: Client, path: string, sessionId: string): Promise<CodeResult> {
  const outputs: CodeOutput[] = [], errors: CodeError[] = [];
  let cursor = "0", stdout = "", stderr = "", truncated = false;
  for (;;) {
    const page = await nextToolboxLogs(client, path, cursor, "text");
    truncated ||= !!page.truncatedHead;
    for (const { channel, data: text } of page.frames) {
      if (channel === "stdout") stdout += text;
      else if (channel === "stderr") stderr += text;
      else if (channel === "display" || channel === "execute_result") {
        const { data } = event(text);
        if (!data || typeof data !== "object" || Array.isArray(data)) throw new SandboxError("Invalid interpreter output.");
        outputs.push({ channel, data: data as Record<string, unknown> });
      } else if (channel === "error") {
        const { ename, evalue, traceback } = event(text);
        if (typeof ename !== "string" || typeof evalue !== "string" ||
            !Array.isArray(traceback) || !traceback.every(line => typeof line === "string")) {
          throw new SandboxError("Invalid interpreter error.");
        }
        errors.push({ ename, evalue, traceback });
      }
    }
    cursor = page.nextCursor;
    if (page.eof) break;
  }
  const status = await client.call<{ state: string; reason: string; exitCode?: number; signal?: string }>(
    "GET", path, { again: true });
  if (status.state !== "terminal") throw new SandboxError("Invalid code process status.");
  const { reason, exitCode = null, signal = null } = status;
  const ok = reason === "exited" && exitCode === 0 && errors.length === 0;
  return { ok, reason, signal, exitCode, sessionId, stdout, stderr, outputs, errors, truncated };
}

export async function runCode(client: Client, path: string, enabled: boolean, code: string,
                              options: CodeOptions = {}): Promise<CodeResult> {
  const route = base(path, enabled) + "/processes";
  const { sessionId, cwd, env, timeout = 600, isolated = false } = options;
  if (typeof isolated !== "boolean" || (isolated && sessionId !== undefined)) {
    throw new SandboxError("Use isolated: true without sessionId.");
  }
  const timeoutMs = processTimeout(timeout === 0 ? 600 : timeout);
  if (!isolated) {
    return execute(client, route, {
      kind: "code", code, sessionId: sessionId === undefined ? undefined : validID(sessionId),
      language: sessionId && options.language === undefined ? undefined : language(options.language),
      cwd: cwd === undefined ? undefined : absolute(cwd), env, timeoutMs,
    });
  }

  const session = await createCodeSession(client, path, enabled, options);
  let result: CodeResult;
  try {
    result = await execute(client, route, { kind: "code", code, sessionId: session.id, timeoutMs });
  } catch (error) {
    try {
      await deleteCodeSession(client, path, enabled, session.id);
    } catch (cleanup) {
      throw new AggregateError([error, cleanup], "Code execution and interpreter cleanup failed.");
    }
    throw error;
  }
  await deleteCodeSession(client, path, enabled, session.id);
  return result;
}

async function execute(client: Client, route: string, body: { sessionId?: string; [key: string]: unknown }): Promise<CodeResult> {
  const initial = await client.call<{ id: string; sessionId: string }>("POST", route, { body });
  const process = route + "/" + encodeURIComponent(validID(initial.id));
  try {
    if (body.sessionId !== undefined && initial.sessionId !== body.sessionId) {
      throw new SandboxError("VMPal started code in a different interpreter session.");
    }
    return await collect(client, process, initial.sessionId);
  } catch (error) {
    // Only interrupt this run. Keep the interpreter and any later runs intact.
    await client.call("POST", process + "/signals", { body: { signal: "SIGINT" }, timeoutMs: 3000 }).catch(() => {});
    throw error;
  }
}
