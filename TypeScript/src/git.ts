import { SandboxError } from "./client.ts";
import { FileAPI, checkedPath } from "./fs.ts";

export interface GitCloneOptions {
  path: string;
  branch?: string;
  depth?: number;
  commitId?: string;
}

export interface GitCommitOptions {
  author: string;
  email: string;
  allowEmpty?: boolean;
}

/** The commit endpoint returns just the full commit hash. */
export interface GitCommitResult { hash: string }

export interface GitCommit extends GitCommitResult {
  author: string;
  email: string;
  /** Author date in ISO 8601 format. */
  timestamp: string;
  /** The subject of the commit. */
  message: string;
}

function validHash(hash: unknown): hash is string {
  return typeof hash === "string" && /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i.test(hash);
}

function validText(text: unknown): text is string {
  return typeof text === "string" && !!text.trim() && !text.includes("\0") && Buffer.from(text).toString() === text;
}

export interface GitStatus {
  currentBranch: string;
  branchPublished: boolean;
  ahead: number;
  behind: number;
  fileStatus: { name: string; staging: string; worktree: string; extra: string }[];
}

export interface GitRemote { name: string; url: string }
export interface GitPullOptions { remote?: string; branch?: string; username?: string; password?: string }
export interface GitPushOptions extends GitPullOptions { setUpstream?: boolean }
export interface GitResetOptions {
  mode?: "mixed" | "soft" | "hard" | "merge" | "keep";
  target?: string;
  files?: readonly string[];
}
export interface GitRestoreOptions { source?: string; staged?: boolean; worktree?: boolean }
export interface GitConfigOptions { scope?: "global" | "local"; path?: string }

function source(url: string): string {
  if (typeof url !== "string" || !url.trim() || url.startsWith("-") || /[\r\n\0]/.test(url) || Buffer.byteLength(url) > 4096) {
    throw new SandboxError("Invalid Git source.");
  }
  if (!url.includes(":")) url = checkedPath(url);
  else if (url.includes("://")) {
    let remote: URL;
    try { remote = new URL(url); } catch { throw new SandboxError("Invalid Git URL."); }
    if (["http:", "https:"].includes(remote.protocol) && (remote.username || remote.password)) {
      throw new SandboxError("Provide a Git URL without embedded HTTP credentials.");
    }
  }
  return url;
}

function gitFiles(files: readonly string[]): string[] {
  if (!Array.isArray(files) || !files.length) throw new SandboxError("Specify at least one Git path.");
  const paths = Array.from(files);
  for (const file of paths) {
    if (typeof file !== "string" || !file || file.startsWith("/") || file.startsWith(":") ||
        file.split("/").includes("..") || /[\r\n\0]/.test(file) ||
        Buffer.byteLength(file) > 4096 || Buffer.from(file).toString() !== file) {
      throw new SandboxError("Use repository-relative Git paths without traversal or pathspec magic.");
    }
  }
  return paths;
}

function ref(name: string): string {
  if (!validText(name) || name.startsWith("-") || /[\r\n]/.test(name) || Buffer.byteLength(name) > 4096) {
    throw new SandboxError("Invalid Git reference.");
  }
  return name;
}

function flag(value: boolean): boolean {
  if (typeof value !== "boolean") throw new SandboxError("Expected a boolean Git option.");
  return value;
}

function transfer(path: string, { remote, branch, username, password }: GitPullOptions) {
  if (remote !== undefined && ref(remote).includes(":")) throw new SandboxError("Use a Git remote name.");
  if (branch !== undefined) ref(branch);
  for (const value of [username, password]) {
    if (value !== undefined && (!validText(value) || /[\r\n]/.test(value) || Buffer.byteLength(value) > 4096)) {
      throw new SandboxError("Invalid Git credentials.");
    }
  }
  return { path: checkedPath(path), remote, branch, username, password };
}

function config(key: string, { path, scope = path === undefined ? "global" : "local" }: GitConfigOptions): Record<string, string> {
  if (!validText(key) || !/^[a-z0-9][a-z0-9-]*(\..+)?\.[a-z][a-z0-9-]*$/i.test(key)) {
    throw new SandboxError("Invalid Git configuration key.");
  }
  if (scope === "local" && path !== undefined) return { key, scope, path: checkedPath(path) };
  if (scope === "global" && path === undefined) return { key, scope };
  throw new SandboxError("Use a repository path for local Git settings only.");
}

/** Use a Linux image with Git installed. Commands run as the sandbox user. */
export class Git extends FileAPI {
  async init(path: string): Promise<void> {
    await this.json("POST", "/git/init", undefined, { path: checkedPath(path) });
  }

  /** Clone a remote or a repository already in this sandbox. Select a branch or a commit. */
  async clone(url: string, options: GitCloneOptions): Promise<void> {
    if (!options || Object.keys(options).some(k => !["path", "branch", "depth", "commitId"].includes(k))) {
      throw new SandboxError("Expected Git clone options path, branch, depth or commitId.");
    }
    const { path, branch, depth, commitId } = options;
    url = source(url);
    if ((branch !== undefined && commitId !== undefined) ||
        (depth !== undefined && (!Number.isInteger(depth) || depth < 1 || depth > 2147483647)) ||
        (branch !== undefined && (typeof branch !== "string" || !branch || branch.startsWith("-") || /[\r\n\0]/.test(branch) || Buffer.byteLength(branch) > 4096)) ||
        (commitId !== undefined && (typeof commitId !== "string" || !/^[a-f0-9]{4,64}$/i.test(commitId)))) {
      throw new SandboxError("Invalid Git clone options. Choose a branch or commit and a positive depth.");
    }
    await this.json("POST", "/git/clone", undefined, { url, path: checkedPath(path), branch, depth, commit_id: commitId });
  }

  /** Stage repository-relative paths. Use ["."] to stage the entire working tree. */
  async add(path: string, files: readonly string[]): Promise<void> {
    const paths = gitFiles(files);
    await this.json("POST", "/git/add", undefined, { path: checkedPath(path), files: paths });
  }

  /** Commit staged changes locally. Supply the name and email to record in Git. */
  async commit(path: string, message: string, options: GitCommitOptions): Promise<GitCommitResult> {
    if (!options || Object.keys(options).some(k => !["author", "email", "allowEmpty"].includes(k))) {
      throw new SandboxError("Expected Git commit options author, email and optional allowEmpty.");
    }
    const { author, email, allowEmpty } = options;
    if (!validText(message) || !validText(author) || !validText(email) || /[\r\n<>]/.test(author + email) ||
        (allowEmpty !== undefined && typeof allowEmpty !== "boolean")) {
      throw new SandboxError("Provide a commit message, author and email. allowEmpty must be a boolean.");
    }
    const result = await this.json<GitCommitResult>("POST", "/git/commit", undefined, {
      path: checkedPath(path), message, author, email, allow_empty: allowEmpty,
    });
    if (!validHash(result?.hash)) throw new SandboxError("Missing Git commit hash. Check history before retrying.");
    return { hash: result.hash };
  }

  /** List commits from HEAD, newest first. The toolbox returns one unpaginated list. */
  async history(path: string): Promise<GitCommit[]> {
    const commits = await this.json<GitCommit[]>("GET", "/git/history", { path: checkedPath(path) });
    if (!Array.isArray(commits) || commits.some(c => !validHash(c?.hash) ||
        ![c.author, c.email, c.timestamp, c.message].every(value => typeof value === "string"))) {
      throw new SandboxError("Invalid Git history.");
    }
    return commits;
  }

  status(path: string): Promise<GitStatus> {
    return this.json("GET", "/git/status", { path: checkedPath(path) });
  }

  async listBranches(path: string): Promise<string[]> {
    const result = await this.json<{ branches: string[] }>("GET", "/git/branches", { path: checkedPath(path) });
    if (!Array.isArray(result?.branches) || result.branches.some(b => !validText(b))) throw new SandboxError("Invalid Git branch list.");
    return result.branches;
  }

  /** Create a branch at HEAD without switching to it. */
  async createBranch(path: string, name: string): Promise<void> {
    await this.json("POST", "/git/branches", undefined, { path: checkedPath(path), name: ref(name) });
  }

  async deleteBranch(path: string, name: string, { force = false }: { force?: boolean } = {}): Promise<void> {
    await this.json("DELETE", "/git/branches", undefined, { path: checkedPath(path), name: ref(name), force: flag(force) });
  }

  async checkoutBranch(path: string, name: string): Promise<void> {
    await this.json("POST", "/git/checkout", undefined, { path: checkedPath(path), branch: ref(name) });
  }

  async listRemotes(path: string): Promise<GitRemote[]> {
    const result = await this.json<{ remotes: GitRemote[] }>("GET", "/git/remotes", { path: checkedPath(path) });
    if (!Array.isArray(result?.remotes) || result.remotes.some(r => !validText(r?.name) || typeof r.url !== "string")) {
      throw new SandboxError("Invalid Git remote list.");
    }
    return result.remotes;
  }

  async addRemote(path: string, name: string, url: string): Promise<void> {
    await this.json("POST", "/git/remotes", undefined, { path: checkedPath(path), name: ref(name), url: source(url) });
  }

  /** Fast-forward only. Supply credentials only to trusted repositories in trusted sandboxes. */
  async pull(path: string, options: GitPullOptions = {}): Promise<void> {
    await this.json("POST", "/git/pull", undefined, transfer(path, options));
  }

  /** Push the selected branch. Defaults to the current branch and origin. */
  async push(path: string, options: GitPushOptions = {}): Promise<void> {
    const { setUpstream = false } = options;
    await this.json("POST", "/git/push", undefined, { ...transfer(path, options), setUpstream: flag(setUpstream) });
  }

  /** Unstage files or reset to a revision. Hard reset discards tracked changes. */
  async reset(path: string, { mode = "mixed", files, target }: GitResetOptions = {}): Promise<void> {
    if (!["mixed", "soft", "hard", "merge", "keep"].includes(mode) || (files !== undefined && mode !== "mixed")) {
      throw new SandboxError("Use mixed, soft, hard, merge or keep. Only mixed accepts files.");
    }
    await this.json("POST", "/git/reset", undefined, {
      path: checkedPath(path), mode, target: target === undefined ? undefined : ref(target),
      files: files === undefined ? undefined : gitFiles(files),
    });
  }

  /** Git defaults to restoring files in the working tree. */
  async restore(path: string, files: readonly string[], { source, staged = false, worktree = false }: GitRestoreOptions = {}): Promise<void> {
    await this.json("POST", "/git/restore", undefined, {
      path: checkedPath(path), files: gitFiles(files), source: source === undefined ? undefined : ref(source),
      staged: flag(staged), worktree: flag(worktree),
    });
  }

  /** Read a sandbox-wide setting, or provide a repository path for local scope. */
  async getConfig(key: string, options: GitConfigOptions = {}): Promise<string | null> {
    const raw = await this.json<{ value: string | null }>("GET", "/git/config", config(key, options));
    if (raw?.value !== null && typeof raw?.value !== "string") throw new SandboxError("Invalid Git configuration value.");
    return raw.value;
  }

  async setConfig(key: string, value: string, options: GitConfigOptions = {}): Promise<void> {
    if (typeof value !== "string" || value.includes("\0") || Buffer.from(value).toString() !== value) {
      throw new SandboxError("Invalid Git configuration value.");
    }
    await this.json("POST", "/git/config", undefined, { ...config(key, options), value });
  }
}
