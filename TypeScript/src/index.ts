/**
 * Run disposable Linux sandboxes locally or through VMPal Fleet.
 *
 *     import { Sandbox } from "@tableplus/vmpal";
 *
 *     await using box = await Sandbox.create("node:22", { network: "internet" });
 *     await box.files.upload("./app", "/workspace");
 *     const result = await box.exec(["npm", "test"]);
 *     await box.files.download("/workspace/reports", "./reports");
 */
export { SandboxError, VMPalNotRunning } from "./client.ts";
export { Command, CommandFailed, Files, Sandbox } from "./sandbox.ts";
export type { CreateOptions, ExecOptions, Result, SandboxInfo, StartOptions } from "./sandbox.ts";
