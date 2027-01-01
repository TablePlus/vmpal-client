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
    if (!Array.isArray(files) || !files.length) throw new SandboxError("Specify at least one Git path.");
    const paths = Array.from(files);
    for (const file of paths) {
      if (typeof file !== "string" || !file || file.startsWith("/") || file.startsWith(":") ||
          file.split("/").includes("..") || /[\r\n\0]/.test(file) ||
          Buffer.byteLength(file) > 4096 || Buffer.from(file).toString() !== file) {
        throw new SandboxError("Use repository-relative Git paths without traversal or pathspec magic.");
      }
    }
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
}
