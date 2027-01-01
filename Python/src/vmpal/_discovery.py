"""Status waits and server-side filtering for sandboxes."""
from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Iterator, Mapping, Sequence

from . import _fleet
from ._client import Client, SandboxError
from ._lifecycle import deadline

_CREATING = ("queued", "pending", "assigned", "booting")
_STATUSES = (*_CREATING, "running", "pausing", "paused", "stopping", "stopped", "deleting", "deleted", "failed", "lost")
_SORT = ("created_at", "updated_at", "last_activity_at", "name", "cores", "memory_mib", "disk_mib")


@dataclass(frozen=True)
class SearchPage:
    sandboxes: list[dict[str, Any]]
    next_cursor: str | None
    total: int
    total_relation: str


def _target(until: str) -> str:
    if until == "ready":
        return "running"
    if until not in _STATUSES:
        raise SandboxError("Unknown sandbox status.")
    return until


def _keyed(client: Client) -> Client:
    if not client.keyed:
        raise SandboxError("Sandbox queries require a Settings or Fleet client key.")
    return client


def _items(page: dict[str, Any]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    items = []
    for item in page["sandboxes"]:
        identifier = item.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", identifier) or identifier in seen:
            raise SandboxError("Invalid or repeated sandbox in response.")
        seen.add(identifier)
        items.append(_fleet.info(item))
    return items


def _query(q: str, name: str, status: str | Sequence[str], classes: str | Sequence[str],
           labels: Mapping[str, str] | None, persistent: bool | None, sort: str, order: str,
           limit: int, cursor: str | None) -> dict[str, Any]:
    if type(limit) is not int or not 1 <= limit <= 200:
        raise SandboxError("Limit must be from 1 to 200.")
    if order not in ("", "asc", "desc") or sort and sort not in _SORT:
        raise SandboxError("Invalid sandbox sort field or order.")
    statuses = []
    for value in (status,) if isinstance(status, str) else status:
        statuses.extend(_CREATING if value == "creating" else (_target(value),))
    classes = (classes,) if isinstance(classes, str) else classes
    if any(c not in ("linux", "vm") for c in classes):
        raise SandboxError("Class must be linux or vm.")
    fields = {"q": q, "name": name, "status": ",".join(statuses), "class": ",".join(classes),
              "sort": sort, "order": order, "cursor": cursor}
    query: dict[str, Any] = {k: v for k, v in fields.items() if v}
    query["limit"] = limit
    if labels is not None:
        if not isinstance(labels, Mapping) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in labels.items()):
            raise SandboxError("Labels must map strings to strings.")
        query["labels"] = json.dumps(dict(labels))
    if persistent is not None:
        if not isinstance(persistent, bool):
            raise SandboxError("Persistent must be a boolean.")
        query["persistent"] = str(persistent).lower()
    if cursor is not None and not isinstance(cursor, str):
        raise SandboxError("Invalid search cursor.")
    return query


def _page(client: Client, query: dict[str, Any]) -> SearchPage:
    data = client.call("GET", "/sandboxes/search", query, again=True)
    cursor = data.get("next_cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise SandboxError("Invalid search cursor.")
    return SearchPage(_items(data), cursor, data["total"], data["total_relation"])


def _all(client: Client, query: dict[str, Any]) -> Iterator[dict[str, Any]]:
    seen = {query.get("cursor")}
    while True:
        page = _page(client, query)
        if page.next_cursor and page.next_cursor in seen:
            raise SandboxError("Repeated search cursor.")
        yield from page.sandboxes
        if not page.next_cursor:
            return
        seen.add(page.next_cursor)
        query = {**query, "cursor": page.next_cursor}


class DiscoveryMixin:
    id: str
    _client: Client
    _path: str

    def wait(self, until: str = "ready", *, timeout: float = 600) -> dict[str, Any]:
        """Return the sandbox in the requested state. The caller retains ownership on timeout."""
        target = _target(until)
        end = deadline(timeout)
        if not self._client.keyed and target != "running":
            raise SandboxError("Waiting for other states requires a Settings or Fleet client key.")
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise SandboxError(f"Timed out waiting for sandbox state {until}.")
            if self._client.keyed:
                query = {"wait": target, "timeout_ms": max(1, int(min(left, 25) * 1000) - 100)}
                data = _fleet.info(self._client.call("GET", self._path, query, timeout=min(35, left), again=True))
            else:
                data = self._client.call("GET", self._path, wait=math.ceil(min(25, left)), timeout=min(35, left), again=True)
            if data.get("id") != self.id:
                raise SandboxError("VMPal returned a different sandbox ID.")
            status = data.get("status") or ("running" if data["state"] == "ready" else data["state"])
            if status == target:
                return data
            if status in ("failed", "lost", "deleted") or (not self._client.keyed and data["state"] != "creating"):
                message = data.get("error") or data.get("endReason") or f"The sandbox is {status}."
                raise SandboxError(self._client.redacted(str(message)))


class DiscoveryOperations:
    __slots__ = ()
    _client: Client

    def batch_wait(self, ids: Sequence[str], *, until: str = "ready", timeout: float = 25) -> list[dict[str, Any]]:
        """One poll. Return visible records in input order after any match, exit, missing ID or timeout."""
        target = _target(until)
        deadline(timeout)
        if timeout > 60:
            raise SandboxError("Batch wait timeout cannot exceed 60 seconds.")
        if isinstance(ids, str) or not 1 <= len(ids) <= 200:
            raise SandboxError("Provide 1 to 200 sandbox IDs.")
        if any(not isinstance(i, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", i) for i in ids) or len(set(ids)) != len(ids):
            raise SandboxError("Invalid or repeated sandbox ID.")
        query = {"ids": ",".join(ids), "wait": target, "timeout_ms": math.ceil(timeout * 1000)}
        result = _items(_keyed(self._client).call("GET", "/sandboxes/batch-wait", query, timeout=timeout + 10, again=True))
        index = {identifier: i for i, identifier in enumerate(ids)}
        if any(item["id"] not in index for item in result):
            raise SandboxError("VMPal returned an unexpected sandbox ID.")
        return sorted(result, key=lambda item: index[item["id"]])

    def search(self, q: str = "", *, name: str = "", status: str | Sequence[str] = (), classes: str | Sequence[str] = (),
               labels: Mapping[str, str] | None = None, persistent: bool | None = None, sort: str = "",
               order: str = "", limit: int = 100, cursor: str | None = None) -> SearchPage:
        """Fetch one page of matching sandboxes. Pass next_cursor with the same filters to continue."""
        query = _query(q, name, status, classes, labels, persistent, sort, order, limit, cursor)
        return _page(_keyed(self._client), query)

    def search_all(self, q: str = "", *, name: str = "", status: str | Sequence[str] = (), classes: str | Sequence[str] = (),
                   labels: Mapping[str, str] | None = None, persistent: bool | None = None, sort: str = "",
                   order: str = "", limit: int = 100, cursor: str | None = None) -> Iterator[dict[str, Any]]:
        """Read matching sandboxes lazily. Limit sets the page size. Stop iterating to stop fetching."""
        query = _query(q, name, status, classes, labels, persistent, sort, order, limit, cursor)
        return _all(_keyed(self._client), query)

    def find_by_name(self, name: str) -> list[dict[str, Any]]:
        """List all exact, case-sensitive matches, excluding deleting and deleted sandboxes."""
        if not isinstance(name, str) or not name.strip():
            raise SandboxError("Specify a non-blank sandbox name.")
        return [item for item in self.search_all(name=name) if item.get("name") == name
                and item.get("status", item["state"]) not in ("deleting", "deleted")]
