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
export { SandboxError, VMPalNotRunning, type SandboxClientOptions, type TransferOptions } from "./client.ts";
export { BadRequestError, AuthenticationError, ForbiddenError, NotFoundError, ConflictError, RequestTimeoutError,
  RateLimitError, CapacityError, ServiceUnavailableError } from "./errors.ts";
export { FleetClient, FleetComputer, FleetError, FleetCommandFailed } from "./hosts.ts";
export type { FleetAuditActionGroup, FleetAuditActionList, FleetAuditEvent, FleetAuditOptions, FleetAuditPage,
  FleetComputerOptions, FleetExecOptions, FleetResult, FleetStatus } from "./hosts.ts";
export { Processes, Terminals, ProcessHandle, ShellSession } from "./process.ts";
export type { ProcessLogEvent } from "./process-stream.ts";
export type { ProcessInfo, ProcessLogs, ProcessFrame, ProcessOptions, ProcessListOptions, ProcessKillOptions,
  ShellSessionOptions, ShellCommandOptions } from "./process.ts";
export type { AccessToken, APIKeyInfo, AccessTokenOptions, NetworkPolicy, NetworkPolicyState, SecretBinding,
  SecretBindings, ProjectSecret, ProjectSecretOptions, RevisionOptions, MCPEndpoint, MCPEndpointOptions, LiveView, LiveViewOptions } from "./policy.ts";
export type { HandoffOptions, WebTerminalOptions } from "./browser.ts";
export type { SearchOptions, SearchPage, WaitOptions, SandboxStatus } from "./discovery.ts";
export type { BuildOptions, BuildResult } from "./build.ts";
export { SandboxPool } from "./pool.ts";
export { Ports } from "./preview.ts";
export type { PreviewEndpoint, PreviewLink, SignedPreviewLink, SystemMetrics } from "./preview.ts";
export type { GitRemote, GitPullOptions, GitPushOptions, GitResetOptions, GitRestoreOptions, GitConfigOptions } from "./git.ts";
export type { FilePermissionsOptions, FileReplaceResult, SignedFileLink } from "./fs.ts";
export { Git } from "./git.ts";
export type { GitStatus, GitCloneOptions, GitCommit, GitCommitOptions, GitCommitResult } from "./git.ts";
export type { FileInfo, FileMatch, GrepResult, GlobResult, BulkReadResult, BulkWriteResult, FileEvent, FileWatch } from "./fs.ts";
export { PTY } from "./pty.ts";
export type { PTYOptions, PTYChunk, PTYExit } from "./pty.ts";
export type { CodeLanguage, CodeOptions, CodeResult, CodeError, CodeOutput, CodeSession, CodeSessionOptions } from "./code.ts";
export type { Image, Volume, VolumeMount, LifecycleOptions, LifecyclePolicy } from "./lifecycle.ts";
export { Computer } from "./computer.ts";
export type { DesktopStatus } from "./linux-desktop.ts";
export type { FailureRecordingOptions } from "./failure-recording.ts";
export { Recordings, type Recording, type RecordingOptions } from "./recordings.ts";
export type { ClickOptions, ScreenshotOptions, ComputerTree, ComputerDisplay, ComputerWindow, ComputerElement, ComputerPosition,
  ComputerFindOptions, ComputerWaitOptions, ElementOptions, TextWaitOptions, DesktopStep, FailureDiagnostics } from "./computer.ts";
export { Command, CommandFailed, Files, Sandbox, SandboxClient } from "./sandbox.ts";
export type { CloneOptions, CreateOptions, ExecOptions, Result, SandboxInfo, StartOptions } from "./sandbox.ts";
export type { MatrixTarget, MatrixResult, MatrixOptions } from "./matrix.ts";
