import { mkdtemp, open, realpath, stat, unlink } from "node:fs/promises";
import { join } from "node:path";
import { SandboxError } from "./client.ts";
import type { Computer, ComputerElement, ComputerTree } from "./computer.ts";
import type { Recording, RecordingOptions } from "./recordings.ts";

export interface FailureRecordingOptions extends RecordingOptions {
  /** Save structural UI geometry and common control roles. No labels, values or URLs. */
  includeTree?: boolean;
}

function layout(tree: ComputerTree) {
  // Only allow known numbers and control roles. Even a window title may contain a key.
  const number = (n?: number) => Number.isSafeInteger(n) ? n : undefined;
  const roles = new Set(["button", "text field", "checkbox", "link", "menu", "list", "image", "tab", "slider"]);
  const controls = (items?: ComputerElement[]) => (items ?? []).map(item => ({
    x: number(item.x), y: number(item.y), width: number(item.width), height: number(item.height),
    role: roles.has(item.role) ? item.role : undefined,
  }));
  return {
    screen: { width: number(tree.screen.width), height: number(tree.screen.height) },
    windows: tree.windows.map(window => ({
      box: Array.isArray(window.box) && window.box.length === 4 && window.box.every(Number.isSafeInteger) ? window.box : undefined,
      elements: controls(window.elements),
    })),
    prompt: { elements: controls(tree.prompt?.elements) },
    shell: controls(tree.shell),
  };
}

async function saveFailure(ui: Computer, root: string, clip: Recording | undefined, includeTree: boolean) {
  const report = await ui.captureFailure();
  const directory = await mkdtemp(join(root, "vmpal-failure-"));
  const unavailable: string[] = [...report.unavailable];
  async function save(name: string, data: Buffer | string) {
    const file = join(directory, name);
    const handle = await open(file, "wx", 0o600);
    try {
      try { await handle.writeFile(data); } finally { await handle.close(); }
    } catch (error) {
      await unlink(file).catch(() => {});
      throw error;
    }
  }

  if (report.screenshot) {
    try { await save("screenshot.png", report.screenshot); } catch { unavailable.push("screenshot"); }
  }
  if (includeTree && report.tree) {
    try { await save("tree.json", JSON.stringify(layout(report.tree))); } catch { unavailable.push("tree"); }
  }
  if (clip?.state === "ready") {
    try {
      const video = await ui.recordings.download(clip.id);
      if (video.length !== clip.bytes) throw new SandboxError("Incomplete recording.");
      await save("recording.mp4", video);
    } catch { unavailable.push("recording"); }
  } else {
    unavailable.push("recording");
  }
  await save("diagnostics.json", JSON.stringify({
    capturedAt: report.capturedAt,
    steps: report.steps.map(({ action, elapsedMs, ok }) => ({ action, elapsedMs, ok })),
    unavailable,
  }, null, 2));
}

export async function recordOnFailure<T>(ui: Computer, directory: string, run: () => T | Promise<T>,
                                         { includeTree = false, ...options }: FailureRecordingOptions): Promise<T> {
  if (typeof includeTree !== "boolean") throw new SandboxError("includeTree must be a boolean.");
  if (typeof run !== "function") throw new SandboxError("Specify a desktop test callback.");
  if (typeof directory !== "string" || !directory.trim() || !(await stat(directory).catch(() => undefined))?.isDirectory()) {
    throw new SandboxError("Specify an existing directory for failure artifacts.");
  }
  const root = await realpath(directory);
  const started = await ui.recordings.start(options);
  let failed = true;
  try {
    const value = await run();
    failed = false;
    return value;
  } finally {
    try {
      // Stop is idempotent. A lost reply may already have finalized the clip.
      const stop = () => ui.recordings.stop(started.id);
      const clip = await stop().catch(stop).catch(() => undefined);
      if (failed) await saveFailure(ui, root, clip, includeTree).catch(() => {});
    } finally {
      try { await ui.recordings.delete(started.id); }
      catch {
        if (!failed) throw new SandboxError("Could not discard the recording. Check this clone's recordings.");
      }
    }
  }
}
