"""Run commands as the signed-in user on a Fleet computer."""

from __future__ import annotations

import http.client
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

_MAX_RESPONSE = 8 << 20
_HOST_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


class _NoUUID:
    """Distinguish an omitted option from an explicit None from os.getenv()."""


_NO_UUID = _NoUUID()


class FleetError(RuntimeError):
    """Fleet could not resolve a computer, execute a command or return its result."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class FleetResult:
    """A finished command. Long output may contain only its last 24 KiB per stream."""

    state: str
    job_id: str
    exit_code: int | None
    stdout: str
    stderr: str
    user: str
    elevated: bool | None
    truncated: bool
    timed_out: bool
    cancelled: bool
    error: str

    @property
    def ok(self) -> bool:
        return (self.state == "completed" and self.exit_code == 0
                and not (self.timed_out or self.cancelled or self.error))


class FleetCommandFailed(FleetError):
    """A host command run with check=True did not succeed."""

    def __init__(self, result: FleetResult):
        self.result = result
        reason = "timed out" if result.timed_out else "cancelled" if result.cancelled else "failed"
        code = f" (exit status {result.exit_code})" if result.exit_code is not None else ""
        super().__init__(f"Fleet command {reason}{code}.")


@dataclass(frozen=True)
class FleetAuditActionGroup:
    """Full action names for one Fleet target type."""

    target_type: str
    actions: list[str]


@dataclass(frozen=True)
class FleetAuditActionList:
    targets: list[FleetAuditActionGroup]


@dataclass(frozen=True)
class FleetAuditEvent:
    """One activity summary. The timestamp is RFC 3339 and host_id is the visible Fleet UUID."""

    id: str
    at: str
    actor_kind: str
    actor: str
    action: str
    host_id: str
    host: str
    tool: str
    outcome: str


@dataclass(frozen=True)
class FleetAuditPage:
    """Up to 50 events, newest first. An empty next_before marks the final page."""

    events: list[FleetAuditEvent]
    next_before: str


_AUDIT_ACTION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")


def _audit_id(value: object) -> bool:
    return (isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None
            and int(value) <= 2**63 - 1)


class FleetClient:
    """Connect to VMPal Fleet with a personal API token from Account › AI Apps and API Tokens."""

    __slots__ = ("_token",)

    def __init__(self, token: str):
        if (not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token)
                or token.lower().startswith(("vmpal_sk_", "vmpal_sb_", "vmpfr_"))):
            raise FleetError("Pass a Fleet API token from Account › AI Apps and API Tokens.")
        self._token = token

    def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        # Fleet's stateless MCP endpoint returns one JSON response. Send directly,
        # with no proxy, redirects or automatic retry of a potentially started job.
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}}).encode()
        connection = http.client.HTTPSConnection("vmpal.com", timeout=60)
        try:
            connection.set_debuglevel(0)
            connection.request("POST", "/v1/fleet/mcp", body, {
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-06-18",
            })
            response = connection.getresponse()
            if response.status != 200:
                raise FleetError(f"Fleet returned HTTP {response.status} for {name}.", response.status)
            raw = response.read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE:
                raise FleetError("Fleet response exceeded the size limit.")
        except (OSError, http.client.HTTPException):
            raise FleetError(f"Could not receive the Fleet response for {name}.") from None
        finally:
            connection.close()
        try:
            return self._unpack(json.loads(raw))
        except (ValueError, RecursionError):
            raise FleetError(f"Invalid Fleet response for {name}.") from None

    def _unpack(self, reply: Any) -> dict[str, Any]:
        if (not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0"
                or type(reply.get("id")) is not int or reply["id"] != 1):
            raise ValueError
        if "error" in reply:
            error = reply["error"]
            message = error.get("message") if isinstance(error, dict) else None
            raise self._error(message)
        result = reply.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("isError", False), bool):
            raise ValueError
        content = result.get("content", [])
        if not isinstance(content, list):
            raise ValueError
        text = next((item.get("text") for item in content if isinstance(item, dict)
                     and item.get("type") == "text"), None)
        if result.get("isError"):
            raise self._error(text)
        data = result.get("structuredContent")
        if data is None and isinstance(text, str):
            data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError
        return data

    def _error(self, message: Any) -> FleetError:
        if not isinstance(message, str) or not message:
            return FleetError("The Fleet tool failed.")
        return FleetError(message.replace(self._token, "[token]")[:1024])

    def list_audit_actions(self) -> FleetAuditActionList:
        """List supported filters, including actions with no recorded events."""
        rows = self._call("fleet_list_audit_actions", {}).get("targets")
        if not isinstance(rows, list):
            raise FleetError("Expected a Fleet audit action catalog.")
        targets = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise FleetError("Invalid Fleet audit target.")
            target, actions = row.get("targetType"), row.get("actions")
            if (not isinstance(target, str) or not _AUDIT_ACTION.fullmatch(target) or "." in target
                    or target in seen or not isinstance(actions, list) or not actions):
                raise FleetError("Invalid Fleet audit target.")
            seen.add(target)
            for name in actions:
                if (not isinstance(name, str) or not _AUDIT_ACTION.fullmatch(name)
                        or not name.startswith(target + ".") or name == target + "." or name in seen):
                    raise FleetError("Invalid Fleet audit action.")
                seen.add(name)
            targets.append(FleetAuditActionGroup(target, actions))
        return FleetAuditActionList(targets)

    def list_audit_logs(self, *, action: str = "", before: str = "") -> FleetAuditPage:
        """Read Fleet Activity with an optional exact action and the preceding page's next_before."""
        args: dict[str, Any] = {"summary": True}
        if action != "":
            if not isinstance(action, str) or not _AUDIT_ACTION.fullmatch(action):
                raise FleetError("Invalid Fleet audit action.")
            args["action"] = action
        if before != "":
            if not _audit_id(before):
                raise FleetError("Invalid Fleet audit cursor.")
            args["cursor"] = before
        data = self._call("fleet_activity", args)
        rows, cursor = data.get("events"), data.get("nextBefore")
        # An older server might return a full, unfiltered activity page.
        if (data.get("summary") is not True or not isinstance(cursor, str)
                or not isinstance(rows, list) or len(rows) > 50):
            raise FleetError("Expected a Fleet activity summary.")
        events = []
        previous = before
        for row in rows:
            if (not isinstance(row, dict) or not _audit_id(row.get("id"))
                    or (previous and int(row["id"]) >= int(previous))
                    or any(not isinstance(row.get(k), str) for k in
                           ("at", "actorKind", "actor", "action", "hostId", "host", "tool", "outcome"))
                    or not row["at"] or not row["actorKind"] or not _AUDIT_ACTION.fullmatch(row["action"])
                    or (action and row["action"] != action)
                    or (row["hostId"] and not _HOST_ID.fullmatch(row["hostId"]))):
                raise FleetError("Invalid Fleet activity event.")
            previous = row["id"]
            events.append(FleetAuditEvent(row["id"], row["at"], row["actorKind"], row["actor"],
                                          row["action"], row["hostId"], row["host"], row["tool"], row["outcome"]))
        if cursor and (len(events) != 50 or cursor != previous):
            raise FleetError("Invalid Fleet activity next cursor.")
        return FleetAuditPage(events, cursor)

    def list_computers(self) -> list[FleetComputer]:
        """List the computers this token can access, including offline computers."""
        rows = self._call("fleet_list_computers", {}).get("computers")
        if not isinstance(rows, list):
            raise FleetError("Invalid Fleet computer list.")
        computers = []
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not _HOST_ID.fullmatch(row["id"]) or not isinstance(row.get("online"), bool)
                    or any(not isinstance(row.get(k, ""), str) for k in ("model", "group"))
                    or any(not isinstance(row.get(k), str) or not row[k].strip() for k in ("name", "system"))):
                raise FleetError("Invalid Fleet computer details.")
            computers.append(FleetComputer(row["id"], row["name"], row["system"], row["online"], self,
                                           model=row.get("model", ""), group=row.get("group", "")))
        return computers

    def computer(self, name_or_id: str | None = None, *, fleet_uuid: str | _NoUUID = _NO_UUID) -> FleetComputer:
        """Select a Fleet computer by UUID or unique name. With both, the name must match that UUID."""
        if fleet_uuid is not _NO_UUID and (not isinstance(fleet_uuid, str) or not _HOST_ID.fullmatch(fleet_uuid)):
            raise FleetError("Provide a valid Fleet UUID.")
        if name_or_id is not None and not isinstance(name_or_id, str):
            raise FleetError("Provide a Fleet computer name or ID.")
        target = (name_or_id or "").strip().casefold()
        if not target and fleet_uuid is _NO_UUID:
            raise FleetError("Provide a Fleet computer name or ID.")
        computers = self.list_computers()
        if isinstance(fleet_uuid, str):
            computers = [c for c in computers if c.id.casefold() == fleet_uuid.casefold()]
        # Never redirect a saved ID to a computer named after a removed device.
        if _HOST_ID.fullmatch(target):
            computers = [c for c in computers if c.id.casefold() == target]
        elif target:
            computers = [c for c in computers if c.name.casefold() == target]
        if len(computers) > 1:
            raise FleetError("Ambiguous Fleet computer. Use its ID.")
        if not computers:
            raise FleetError("No matching Fleet computer.")
        return computers[0]


@dataclass(frozen=True)
class FleetComputer:
    """A snapshot of a Fleet computer. Commands run on the computer itself."""

    id: str
    name: str
    system: str
    online: bool
    _client: FleetClient = field(repr=False, compare=False)
    model: str = ""
    group: str = ""

    def _call(self, name: str, **arguments: Any) -> dict[str, Any]:
        if not isinstance(self.id, str) or not _HOST_ID.fullmatch(self.id):
            raise FleetError("Invalid Fleet computer ID.")
        if self.online is not True:
            raise FleetError("This Fleet computer is offline.")
        return self._client._call(name, {"computer": self.id, "vm": self.id, **arguments})

    def status(self) -> dict[str, Any]:
        """Return the host's live Remote Control status."""
        status = self._call("vmpal_status")
        if status.get("kind") != "computer":
            raise FleetError("Fleet did not return a host computer.")
        if not isinstance(status.get("executionAvailable"), bool):
            raise FleetError("Invalid Fleet computer status.")
        return status

    def exec(self, argv: Sequence[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None,
             timeout_seconds: int | None = None, check: bool = False) -> FleetResult:
        """Run a program with literal arguments as the signed-in user. No shell or elevation is implied."""
        if (not isinstance(argv, (list, tuple)) or not argv
                or any(not isinstance(s, str) or "\0" in s for s in argv) or not argv[0].strip()):
            raise FleetError("Pass a nonempty argument list beginning with a program.")
        options: dict[str, Any] = {"command": argv[0], "args": list(argv[1:]), "waitSeconds": 20}
        if cwd is not None:
            if not isinstance(cwd, str) or not cwd or "\0" in cwd:
                raise FleetError("Pass a nonempty working directory.")
            options["cwd"] = cwd
        if env is not None:
            if not isinstance(env, Mapping) or any(
                not isinstance(k, str) or not k or "=" in k or "\0" in k or not isinstance(v, str) or "\0" in v
                for k, v in env.items()
            ):
                raise FleetError("Pass environment variable names and string values.")
            options["env"] = dict(env)
        if timeout_seconds is not None:
            if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 86400:
                raise FleetError("timeout_seconds must be an integer from 1 to 86400.")
            options["timeoutSeconds"] = timeout_seconds
        if self.status().get("executionAvailable") is not True:
            raise FleetError("Command execution is unavailable on this Fleet computer.")

        # Poll the original job only. The host enforces its timeout (default 30s).
        started = time.monotonic()
        deadline = started + (timeout_seconds or 30) + 60
        data = self._call("vmpal_exec", **options)
        job_id = data.get("jobId", "")
        while data.get("state") in ("running", "cancelling"):
            if not isinstance(job_id, str) or not job_id.strip() or data.get("jobId") != job_id:
                raise FleetError("Fleet returned no matching command job ID.")
            if time.monotonic() >= deadline:
                raise FleetError("Stopped waiting for the Fleet command. It may still be running.")
            delay = data.get("pollAfterMs", 500)
            pause = max(100, min(delay, 2000)) / 1000 if type(delay) is int else 0.5
            time.sleep(max(0, pause - (time.monotonic() - started)))
            started = time.monotonic()
            data = self._call("vmpal_exec_result", jobId=job_id, waitSeconds=20)
        # Windows can omit jobId on the final reply, and return null for
        # the user, error or elevation when unavailable.
        state, code = data.get("state"), data.get("exitCode")
        if (state not in ("completed", "failed")
                or not isinstance(job_id, str) or data.get("jobId", job_id) != job_id
                or (code is not None and type(code) is not int)
                or any(not isinstance(data.get(k, ""), str) for k in ("stdout", "stderr"))
                or any(data.get(k) is not None and not isinstance(data[k], str) for k in ("user", "error"))
                or any(not isinstance(data.get(k, False), bool) for k in ("truncated", "timedOut", "cancelled"))
                or (data.get("elevated") is not None and not isinstance(data["elevated"], bool))):
            raise FleetError("Invalid Fleet command result.")
        result = FleetResult(state, job_id, code, data.get("stdout", ""), data.get("stderr", ""),
                             data.get("user") or "", data.get("elevated"), data.get("truncated", False),
                             data.get("timedOut", False), data.get("cancelled", False), data.get("error") or "")
        if check and not result.ok:
            raise FleetCommandFailed(result)
        return result
