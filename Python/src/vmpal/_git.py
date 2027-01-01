"""Git operations inside keyed Linux image sandboxes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence
from urllib.parse import urlsplit

from ._client import Client, SandboxError
from ._files import _FileAPI, _path, _text


@dataclass(frozen=True)
class GitFileStatus:
    name: str
    staging: str
    worktree: str
    extra: str


@dataclass(frozen=True)
class GitStatus:
    current_branch: str
    branch_published: bool
    ahead: int
    behind: int
    file_status: list[GitFileStatus]


@dataclass(frozen=True)
class GitCommitResult:
    """The full object ID returned by git commit."""

    hash: str


@dataclass(frozen=True)
class GitCommit:
    """History entry with an ISO 8601 author timestamp and the commit subject."""

    hash: str
    author: str
    email: str
    timestamp: str
    message: str


def _commit_hash(item: Any) -> str:
    value = item.get("hash") if isinstance(item, dict) else None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", value):
        raise SandboxError("Invalid Git commit hash. Check the history before retrying a commit.")
    return value


@dataclass(frozen=True)
class GitRemote:
    name: str
    url: str


def _source(url: str) -> str:
    if not _text(url).strip() or url.startswith("-") or re.search(r"[\r\n]", url):
        raise SandboxError("Invalid Git source.")
    if ":" not in url:
        url = _path(url)
    elif "://" in url:
        try:
            remote = urlsplit(url)
            if remote.scheme in ("https", "http") and (remote.username is not None or not remote.hostname):
                raise SandboxError("Provide a Git URL without embedded HTTP credentials.")
        except ValueError:
            raise SandboxError("Invalid Git URL.") from None
    return url


def _files(files: Sequence[str]) -> list[str]:
    if isinstance(files, (str, bytes)) or not isinstance(files, Sequence) or not files:
        raise SandboxError("Specify a nonempty list of repository-relative files.")
    names = list(files)
    for name in names:
        if (_text(name).startswith(("/", ":")) or ".." in name.split("/") or re.search(r"[\r\n]", name)):
            raise SandboxError("Use repository-relative Git paths.")
    return names


def _ref(name: str) -> str:
    if _text(name).startswith("-") or not name.strip() or re.search(r"[\r\n]", name):
        raise SandboxError("Invalid Git reference.")
    return name


def _flag(value: bool) -> bool:
    if type(value) is not bool:
        raise SandboxError("Expected a boolean Git option.")
    return value


def _transfer(path: str, remote: str | None, branch: str | None,
              username: str | None, password: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {"path": _path(path)}
    if remote is not None:
        if ":" in _ref(remote):
            raise SandboxError("Use a Git remote name.")
        body["remote"] = remote
    if branch is not None:
        body["branch"] = _ref(branch)
    for key, value in (("username", username), ("password", password)):
        if value is not None:
            if re.search(r"[\r\n]", _text(value)):
                raise SandboxError("Invalid Git credentials.")
            body[key] = value
    return body


def _config(key: str, scope: str | None, path: str | None) -> dict[str, str]:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*(\..+)?\.[a-zA-Z][a-zA-Z0-9-]*", _text(key)):
        raise SandboxError("Invalid Git configuration key.")
    if scope is None:
        scope = "global" if path is None else "local"
    if scope == "local" and path is not None:
        return {"key": key, "scope": scope, "path": _path(path)}
    if scope == "global" and path is None:
        return {"key": key, "scope": scope}
    raise SandboxError("Use a repository path for local Git settings only.")


class Git(_FileAPI):
    """Use a Linux image with Git installed. Repositories live in the sandbox."""

    def __init__(self, client: Client, toolbox: str | None):
        self._client = client
        self._toolbox = toolbox

    def init(self, path: str) -> None:
        """Create a Git repository inside the sandbox."""
        self._json("POST", "/git/init", body={"path": _path(path)})

    def clone(self, url: str, path: str, *, branch: str | None = None, depth: int | None = None,
              commit_id: str | None = None) -> None:
        """Clone a remote or an existing sandbox repository. Select a branch or commit."""
        url = _source(url)
        body: dict[str, Any] = {"url": url, "path": _path(path)}
        if branch is not None:
            if commit_id is not None or _text(branch).startswith("-") or re.search(r"[\r\n]", branch):
                raise SandboxError("Choose a valid branch or a commit.")
            body["branch"] = branch
        if commit_id is not None:
            if not isinstance(commit_id, str) or not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit_id):
                raise SandboxError("Invalid Git commit ID.")
            body["commit_id"] = commit_id
        if depth is not None:
            if type(depth) is not int or not 1 <= depth <= 2147483647:
                raise SandboxError("Git depth must be a positive integer.")
            body["depth"] = depth
        self._json("POST", "/git/clone", body=body)

    def add(self, path: str, files: Sequence[str]) -> None:
        """Stage repository-relative paths. Pass ["."] to stage the whole working tree."""
        names = _files(files)
        self._json("POST", "/git/add", body={"path": _path(path), "files": names})

    def commit(self, path: str, message: str, *, author: str, email: str, allow_empty: bool = False) -> GitCommitResult:
        """Commit staged changes locally with the supplied author and committer identity."""
        if not isinstance(message, str) or not message.strip() or "\0" in message:
            raise SandboxError("Specify a nonempty Git commit message.")
        for value in (author, email):
            if not isinstance(value, str) or not value.strip() or re.search(r"[\r\n\x00<>]", value):
                raise SandboxError("Specify a Git author and email as separate single-line values.")
        try:
            for field in (message, author, email):
                field.encode()
        except UnicodeError:
            raise SandboxError("Git messages and author details must be valid UTF-8.") from None
        if not isinstance(allow_empty, bool):
            raise SandboxError("allow_empty must be a boolean.")
        body = {"path": _path(path), "message": message, "author": author, "email": email, "allow_empty": allow_empty}
        return GitCommitResult(_commit_hash(self._json("POST", "/git/commit", body=body)))

    def history(self, path: str) -> list[GitCommit]:
        """Read commit subjects and authors in Git log order for the current HEAD."""
        raw = self._json("GET", "/git/history", {"path": _path(path)})
        if not isinstance(raw, list):
            raise SandboxError("Invalid Git history.")
        result = []
        for item in raw:
            commit_id = _commit_hash(item)
            if not all(isinstance(item.get(field), str) for field in ("author", "email", "timestamp", "message")):
                raise SandboxError("Invalid Git history entry.")
            result.append(GitCommit(commit_id, item["author"], item["email"], item["timestamp"], item["message"]))
        return result

    def status(self, path: str) -> GitStatus:
        """Report the branch, upstream distance and working tree changes."""
        raw = self._json("GET", "/git/status", {"path": _path(path)})
        try:
            files = [GitFileStatus(item["name"], item["staging"], item["worktree"], item["extra"])
                     for item in raw["fileStatus"]]
            return GitStatus(raw["currentBranch"], raw["branchPublished"], raw["ahead"], raw["behind"], files)
        except (TypeError, KeyError):
            raise SandboxError("Invalid Git status.") from None

    def list_branches(self, path: str) -> list[str]:
        """List local branches."""
        raw = self._json("GET", "/git/branches", {"path": _path(path)})
        branches = raw.get("branches") if isinstance(raw, dict) else None
        if not isinstance(branches, list) or any(not isinstance(b, str) or not b for b in branches):
            raise SandboxError("Invalid Git branch list.")
        return branches

    def create_branch(self, path: str, name: str) -> None:
        """Create a branch at HEAD without switching to it."""
        self._json("POST", "/git/branches", body={"path": _path(path), "name": _ref(name)})

    def delete_branch(self, path: str, name: str, *, force: bool = False) -> None:
        self._json("DELETE", "/git/branches", body={"path": _path(path), "name": _ref(name), "force": _flag(force)})

    def checkout_branch(self, path: str, name: str) -> None:
        self._json("POST", "/git/checkout", body={"path": _path(path), "branch": _ref(name)})

    def list_remotes(self, path: str) -> list[GitRemote]:
        raw = self._json("GET", "/git/remotes", {"path": _path(path)})
        items = raw.get("remotes") if isinstance(raw, dict) else None
        if not isinstance(items, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("url"), str)
            for item in items
        ):
            raise SandboxError("Invalid Git remote list.")
        return [GitRemote(item["name"], item["url"]) for item in items]

    def add_remote(self, path: str, name: str, url: str) -> None:
        self._json("POST", "/git/remotes", body={"path": _path(path), "name": _ref(name), "url": _source(url)})

    def pull(self, path: str, *, remote: str | None = None, branch: str | None = None,
             username: str | None = None, password: str | None = None) -> None:
        """Fast-forward only. Supply credentials only to trusted repositories in trusted sandboxes."""
        self._json("POST", "/git/pull", body=_transfer(path, remote, branch, username, password))

    def push(self, path: str, *, remote: str | None = None, branch: str | None = None,
             username: str | None = None, password: str | None = None, set_upstream: bool = False) -> None:
        """Push the selected branch. Defaults to the current branch and origin."""
        body = _transfer(path, remote, branch, username, password)
        body["setUpstream"] = _flag(set_upstream)
        self._json("POST", "/git/push", body=body)

    def reset(self, path: str, *, target: str | None = None, mode: str = "mixed",
              files: Sequence[str] | None = None) -> None:
        """Unstage files or reset to a revision. Hard reset discards tracked changes."""
        if mode not in ("mixed", "soft", "hard", "merge", "keep") or (files is not None and mode != "mixed"):
            raise SandboxError("Use mixed, soft, hard, merge or keep. Only mixed accepts files.")
        body: dict[str, Any] = {"path": _path(path), "mode": mode}
        if files is not None:
            body["files"] = _files(files)
        if target is not None:
            body["target"] = _ref(target)
        self._json("POST", "/git/reset", body=body)

    def restore(self, path: str, files: Sequence[str], *, source: str | None = None,
                staged: bool = False, worktree: bool = False) -> None:
        """Restore the specified files. Git defaults to restoring the working tree."""
        body: dict[str, Any] = {"path": _path(path), "files": _files(files),
                                "staged": _flag(staged), "worktree": _flag(worktree)}
        if source is not None:
            body["source"] = _ref(source)
        self._json("POST", "/git/restore", body=body)

    def get_config(self, key: str, *, scope: str | None = None, path: str | None = None) -> str | None:
        """Read a sandbox-wide setting, or provide a repository path for local scope."""
        raw = self._json("GET", "/git/config", _config(key, scope, path))
        if not isinstance(raw, dict) or "value" not in raw or not isinstance(raw["value"], (str, type(None))):
            raise SandboxError("Invalid Git configuration value.")
        return raw["value"]

    def set_config(self, key: str, value: str, *, scope: str | None = None, path: str | None = None) -> None:
        """Set a sandbox-wide setting, or provide a repository path for local scope."""
        if not isinstance(value, str) or "\0" in value:
            raise SandboxError("Invalid Git configuration value.")
        body = _config(key, scope, path)
        body["value"] = value
        self._json("POST", "/git/config", body=body)
