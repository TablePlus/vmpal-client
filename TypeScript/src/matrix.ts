import { SandboxError } from "./client.ts";
import type { Result, Sandbox, SandboxClient } from "./sandbox.ts";

export type MatrixTarget = { name: string; command?: readonly string[]; cwd?: string } & (
  { image: string; vm?: never; computer?: never; sourceLocation?: never } |
  { vm: string; image?: never; computer?: string; sourceLocation?: string }
);
export interface MatrixOptions {
  /** One to sixteen workers. Defaults to three. */
  parallelism?: number;
  /** Seconds per command. Defaults to 600. */
  timeout?: number;
  signal?: AbortSignal;
}
export interface MatrixResult {
  name: string;
  sandboxID?: string;
  ok: boolean;
  result?: Result;
  error?: unknown;
  cleanupError?: unknown;
}

export async function runMatrix(client: Pick<SandboxClient, "create" | "createFromVM">,
  command: readonly string[], targets: readonly MatrixTarget[], options: MatrixOptions): Promise<MatrixResult[]> {
  const { parallelism = 3, timeout = 600, signal } = options;
  if (!Number.isInteger(parallelism) || parallelism < 1 || parallelism > 16 || !Number.isInteger(timeout)
      || timeout <= 0 || !targets.length) {
    throw new SandboxError("Specify targets, 1 to 16 workers and a positive command timeout.");
  }
  const names = new Set<string>();
  const jobs = targets.map(t => {
    if (!t.name?.trim() || names.has(t.name) || (t.image === undefined) === (t.vm === undefined)
        || !(t.vm ?? t.image)?.trim() || (t.image !== undefined && (t.computer !== undefined || t.sourceLocation !== undefined))) {
      throw new SandboxError("Use a unique name and exactly one image or VM. Only VMs take a computer or source location.");
    }
    names.add(t.name);
    const argv = t.command ?? command;
    if (!Array.isArray(argv) || argv.some(a => typeof a !== "string") || !argv[0]?.trim()) {
      throw new SandboxError("Supply a nonempty command argument list.");
    }
    return { ...t, argv: [...argv] };
  });
  let next = 0;
  const results: MatrixResult[] = [];
  async function worker() {
    while (next < jobs.length) {
      const i = next++, t = jobs[i]!;
      const row: MatrixResult = results[i] = { name: t.name, ok: false };
      let box: Sandbox | undefined;
      try {
        signal?.throwIfAborted();
        box = t.vm !== undefined
          ? await client.createFromVM(t.vm, { computer: t.computer, sourceLocation: t.sourceLocation, signal })
          : await client.create(t.image, { signal });
        row.sandboxID = box.id;
        row.result = await box.exec(t.argv, { cwd: t.cwd, timeout, signal });
        row.ok = row.result.ok;
      } catch (error) {
        row.error = error;
      } finally {
        try { await box?.delete(); }
        catch (error) { row.cleanupError = error; row.ok = false; }
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(jobs.length, parallelism) }, worker));
  return results;
}
