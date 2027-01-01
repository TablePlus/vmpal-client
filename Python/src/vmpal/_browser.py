"""Private links for a Linux terminal and explicit desktop handoffs."""
from __future__ import annotations

import re
import threading
import time
from contextlib import suppress
from datetime import datetime
from typing import Callable

from ._client import SandboxError
from ._policy import LiveView, PolicyMixin, _access_token, _request, _valid_grant


class BrowserMixin(PolicyMixin):
    def _browser_link(self, ttl: int, *, handoff: bool) -> tuple[LiveView, str]:
        identifier = self._desktop_id()
        if type(ttl) is not int or not 1 <= ttl <= 3600:
            raise SandboxError("Use a link lifetime of 1–3600 whole seconds.")
        url, key = self._client._address()
        page, route, ops = "/terminal#", "/terminal-token", ["terminal:pty"]
        if handoff:
            page, route, ops = "/live#", "/handoff", ["live:view", "live:control", "live:handoff"]
        data = _request(self._client, "POST", self._path + route, body={"ttl_seconds": ttl}, timeout=min(60, ttl))
        session = data.get("session_id", "") if isinstance(data, dict) else ""
        if handoff and (not isinstance(session, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", session)):
            raise SandboxError("Invalid VMPal handoff session.")
        try:
            grant = _access_token(data)
            if grant.access_token == key or not _valid_grant(grant, ops, ttl):
                raise SandboxError("Invalid VMPal browser grant.")
        except SandboxError:
            if handoff:
                self._cancel_handoff(session)
            raise
        return LiveView(url + page + identifier + "/" + grant.access_token, grant.expires_at), session

    def _cancel_handoff(self, session: str) -> None:
        with suppress(SandboxError):
            _request(self._client, "POST", self._path + "/handoff/" + session + "/cancel", timeout=3)

    def web_terminal(self, *, ttl_seconds: int = 600) -> LiveView:
        """Issue a private, single-use link. Opening it starts a Linux shell."""
        if not self._toolbox:
            raise SandboxError("Use a Linux image with a Settings or Fleet key.")
        return self._browser_link(ttl_seconds, handoff=False)[0]

    def request_handoff(self, *, on_link: Callable[[LiveView], None], timeout_seconds: int = 600,
                        cancel: threading.Event | None = None) -> None:
        """Wait for Take Control followed by Return Control on the desktop.

        on_link should deliver the private link promptly. A callback failure,
        cancellation or timeout revokes the handoff and raises an exception.
        """
        if not callable(on_link):
            raise SandboxError("Supply on_link to deliver the handoff link privately.")
        if cancel is not None and not isinstance(cancel, threading.Event):
            raise SandboxError("Use a threading.Event to cancel the handoff.")
        if cancel is not None and cancel.is_set():
            raise SandboxError("Handoff cancelled.")
        started = time.monotonic()
        link, session = self._browser_link(timeout_seconds, handoff=True)
        path = self._path + "/handoff/" + session + "/"
        completed = False
        try:
            expires = datetime.fromisoformat(link.expires_at.replace("Z", "+00:00")).timestamp()
            deadline = min(started + timeout_seconds, time.monotonic() + expires - time.time())

            def remaining() -> float:
                if cancel is not None and cancel.is_set():
                    raise SandboxError("Handoff cancelled.")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("Handoff timed out.")
                return left

            remaining()
            on_link(link)
            while True:
                result = _request(self._client, "POST", path + "status", timeout=min(5, remaining()))
                remaining()
                state = result.get("state") if isinstance(result, dict) else None
                if state == "returned":
                    completed = True
                    return
                if state not in ("waiting", "controlling"):
                    raise SandboxError("Handoff ended without a confirmed return.")
                wait = min(0.5, remaining())
                if cancel is None:
                    time.sleep(wait)
                else:
                    cancel.wait(wait)
        finally:
            if not completed:
                self._cancel_handoff(session)
