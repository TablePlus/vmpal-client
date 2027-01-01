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
        if isinstance(files, (str, bytes)) or not isinstance(files, Sequence) or not files:
            raise SandboxError("Specify a nonempty list of repository-relative files.")
        names = list(files)
        for name in names:
            if (_text(name).startswith(("/", ":")) or ".." in name.split("/") or re.search(r"[\r\n]", name)):
                raise SandboxError("Use repository-relative Git paths.")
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
