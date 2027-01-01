"""Stateful code execution on client-key Linux sandboxes."""

from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from . import _fleet
from ._client import Client, SandboxError
from ._pty import _milliseconds, _next_logs

CodeLanguage = Literal["python", "javascript", "typescript"]


@dataclass(frozen=True)
class CodeSession:
    """A persistent interpreter inside a sandbox."""

    id: str
    kernel: CodeLanguage
    cwd: str
    active: bool
    created_at: str
    kernel_process_id: str
    process_ids: list[str]


@dataclass(frozen=True)
class CodeOutput:
    """A display or expression result. MIME bundles may include text/plain, application/json or base64 image/png."""

    channel: Literal["display", "execute_result"]
    data: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class CodeError:
    """An exception raised by guest code."""

    ename: str
    evalue: str = field(repr=False)
    traceback: list[str] = field(repr=False)


@dataclass(frozen=True)
class CodeResult:
    """A completed evaluation. Interpreter exceptions are in errors. API failures raise SandboxError."""

    exit_code: int | None
    reason: str
    signal: str | None
    session_id: str
    stdout: str = field(repr=False)
    stderr: str = field(repr=False)
    outputs: list[CodeOutput]
    errors: list[CodeError]
    truncated: bool

    @property
    def ok(self) -> bool:
        return self.reason == "exited" and self.exit_code == 0 and not self.errors


def _language(value: CodeLanguage) -> CodeLanguage:
    if value not in ("python", "javascript", "typescript"):
        raise SandboxError("language must be python, javascript or typescript.")
    return value


def _session(item: dict[str, Any]) -> CodeSession:
    try:
        _fleet.segment(item["id"])
        return CodeSession(item["id"], _language(item["kernel"]), item["cwd"], item["active"],
                           item["createdAt"], item["kernelProcessId"], item["processIds"])
    except (KeyError, TypeError):
        raise SandboxError("Invalid code session.") from None


def _settings(cwd: str | None, env: Mapping[str, str] | None) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if cwd is not None:
        body["cwd"] = _fleet.absolute(cwd)
    if env is not None:
        body["env"] = dict(env)
    return body


def _event(data: str) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except ValueError:
        raise SandboxError("Invalid interpreter event.") from None
    if not isinstance(value, dict):
        raise SandboxError("Invalid interpreter event.")
    return value


def _collect(client: Client, path: str, session_id: str) -> CodeResult:
    stdout: list[str] = []
    stderr: list[str] = []
    outputs: list[CodeOutput] = []
    errors: list[CodeError] = []
    cursor, truncated = "0", False
    while True:
        page = _next_logs(client, path, cursor, "text")
        truncated |= page["truncatedHead"]
        for frame in page["frames"]:
            if not isinstance(frame, dict) or not isinstance(frame.get("data"), str):
                raise SandboxError("Invalid interpreter frame.")
            channel, text = frame.get("channel"), frame["data"]
            if channel == "stdout":
                stdout.append(text)
            elif channel == "stderr":
                stderr.append(text)
            elif channel in ("display", "execute_result"):
                bundle = _event(text).get("data")
                if not isinstance(bundle, dict):
                    raise SandboxError("Invalid interpreter output.")
                outputs.append(CodeOutput(channel, bundle))
            elif channel == "error":
                failure = _event(text)
                name, value, trace = failure.get("ename"), failure.get("evalue"), failure.get("traceback")
                if (not isinstance(name, str) or not isinstance(value, str)
                        or not isinstance(trace, list) or not all(isinstance(line, str) for line in trace)):
                    raise SandboxError("Invalid interpreter error.")
                errors.append(CodeError(name, value, trace))
        cursor = page["nextCursor"]
        if page["eof"]:
            break
    status = client.call("GET", path, again=True)
    if status.get("state") != "terminal" or not status.get("reason"):
        raise SandboxError("Invalid code process status.")
    return CodeResult(status.get("exitCode"), status["reason"], status.get("signal"), session_id,
                      "".join(stdout), "".join(stderr), outputs, errors, truncated)


class CodeMixin:
    _client: Client
    _toolbox: str | None

    def _code_toolbox(self) -> str:
        if not self._toolbox:
            raise SandboxError("Code execution requires a Linux image and a VMPal Settings or Fleet client key.")
        return self._toolbox

    def create_code_session(self, *, language: CodeLanguage = "python", cwd: str | None = None,
                            env: Mapping[str, str] | None = None) -> CodeSession:
        """Start a separate interpreter. Pass its id to run_code and delete_code_session."""
        path = self._code_toolbox() + "/sessions"
        body = {"kernel": _language(language), **_settings(cwd, env)}
        return _session(self._client.call("POST", path, body=body))

    def list_code_sessions(self) -> list[CodeSession]:
        """List explicit sessions and shared interpreters."""
        reply = self._client.call("GET", self._code_toolbox() + "/sessions", again=True)
        return [_session(item) for item in reply["items"]]

    def delete_code_session(self, session_id: str) -> None:
        """Stop an interpreter and discard its variables."""
        self._client.call("DELETE", self._code_toolbox() + "/sessions/" + _fleet.segment(session_id))

    def run_code(self, code: str, *, language: CodeLanguage | None = None, session_id: str | None = None,
                 cwd: str | None = None, env: Mapping[str, str] | None = None, timeout: float = 600,
                 isolated: bool = False) -> CodeResult:
        """Evaluate code in an image with Python or Node installed. TypeScript requires Node 22.13+.

        Calls share a per-language interpreter (Python by default) unless session_id is
        supplied or isolated=True requests a fresh interpreter for this call only.
        Isolation resets interpreter state. Files remain shared. Timeout is in seconds.
        """
        base = self._code_toolbox() + "/processes"
        if not isinstance(code, str):
            raise SandboxError("Code must be a string.")
        if type(isolated) is not bool or (isolated and session_id is not None):
            raise SandboxError("Use isolated=True without a session_id, or isolated=False.")
        body: dict[str, Any] = {"kind": "code", "code": code, "timeoutMs": _milliseconds(timeout) or 600_000}
        if isolated:
            session = self.create_code_session(language="python" if language is None else language, cwd=cwd, env=env)
            body["sessionId"] = session.id
            try:
                result = self._evaluate(base, body)
            except BaseException:
                # Preserve the original failure even if the interpreter has already exited.
                with suppress(Exception):
                    self.delete_code_session(session.id)
                raise
            self.delete_code_session(session.id)
            return result
        body.update(_settings(cwd, env))
        if session_id is not None:
            _fleet.segment(session_id)
            body["sessionId"] = session_id
        if language is not None:
            body["language"] = _language(language)
        elif session_id is None:
            body["language"] = "python"
        return self._evaluate(base, body)

    def _evaluate(self, base: str, body: dict[str, Any]) -> CodeResult:
        # Submitting code can change state. Only reads can be retried.
        initial = self._client.call("POST", base, body=body)
        if not isinstance(initial.get("id"), str):
            raise SandboxError("Invalid code process ID.")
        path = base + "/" + _fleet.segment(initial["id"])
        try:
            if not isinstance(initial.get("sessionId"), str) or not initial["sessionId"]:
                raise SandboxError("Missing interpreter session ID.")
            if "sessionId" in body and initial["sessionId"] != body["sessionId"]:
                raise SandboxError("VMPal returned a different interpreter session ID.")
            return _collect(self._client, path, initial["sessionId"])
        except BaseException:
            # Interrupt only this evaluation, never a later run in the same interpreter.
            with suppress(SandboxError, ValueError):
                self._client.call("POST", path + "/signals", body={"signal": "SIGINT"}, timeout=3)
            raise
