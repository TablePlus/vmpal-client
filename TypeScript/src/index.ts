/**
 * Run sandboxes from Linux images or existing VMs locally or through VMPal Fleet.
 *
 *     import { Sandbox } from "@tableplus/vmpal";
 *
 *     await using box = await Sandbox.create("node:22", { network: "internet" });
 *     await box.files.upload("./app", "/workspace");
 *     const result = await box.exec(["npm", "test"]);
 *     await box.files.download("/workspace/reports", "./reports");
 */
export { SandboxError, VMPalNotRunning } from "./client.ts";
export { SandboxPool } from "./pool.ts";
export { Ports } from "./preview.ts";
export type { PreviewEndpoint, PreviewLink, SignedPreviewLink, SystemMetrics } from "./preview.ts";
export { Git } from "./git.ts";
export type { GitStatus, GitCloneOptions, GitCommit, GitCommitOptions, GitCommitResult } from "./git.ts";
export type { FileInfo, FileMatch, GrepResult, GlobResult, BulkReadResult, BulkWriteResult, FileEvent, FileWatch } from "./fs.ts";
export { PTY } from "./pty.ts";
export type { PTYOptions, PTYChunk, PTYExit } from "./pty.ts";
export type { CodeLanguage, CodeOptions, CodeResult, CodeError, CodeOutput, CodeSession, CodeSessionOptions } from "./code.ts";
export type { Image, Volume, VolumeMount, LifecycleOptions, LifecyclePolicy } from "./lifecycle.ts";
export { Command, CommandFailed, Computer, Files, Sandbox } from "./sandbox.ts";
export type { CloneOptions, CreateOptions, ExecOptions, Result, SandboxInfo, StartOptions } from "./sandbox.ts";
