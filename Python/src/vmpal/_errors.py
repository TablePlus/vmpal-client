"""Typed sandbox refusals. Raw response bodies are never attached to an exception."""
from __future__ import annotations

import json
import time
from email.utils import parsedate_to_datetime
from typing import Callable


class SandboxError(Exception):
    """VMPal refused or couldn't do it. Status is zero when there was no response."""

    def __init__(self, message: str, status: int = 0, *, code: str | None = None, trace_id: str | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.trace_id = trace_id
        self.retry_after = retry_after  # Delay in seconds, including an explicit zero.

    @property
    def retryable(self) -> bool:
        """True only for a temporary refusal due to sandbox capacity."""
        return isinstance(self, CapacityError)


class BadRequestError(SandboxError):
    """The server rejected the request parameters."""


class AuthenticationError(SandboxError):
    """VMPal requires a valid API key."""


class ForbiddenError(SandboxError):
    """The caller cannot access this resource."""


class NotFoundError(SandboxError):
    """The resource could not be found."""


class ConflictError(SandboxError):
    """The operation conflicts with the resource's current state."""


class RequestTimeoutError(SandboxError):
    """The server or gateway timed out."""


class RateLimitError(SandboxError):
    """A rate limit or quota prevented this operation."""


class CapacityError(RateLimitError):
    """The server explicitly refused a request for lack of sandbox capacity."""


class ServiceUnavailableError(SandboxError):
    """The service could not accept this request."""


_STATUS_ERRORS = {
    400: BadRequestError, 401: AuthenticationError, 403: ForbiddenError, 404: NotFoundError,
    408: RequestTimeoutError, 409: ConflictError, 422: BadRequestError, 429: RateLimitError,
    503: ServiceUnavailableError, 504: RequestTimeoutError,
}


def _retry_after(header: str | None) -> float | None:
    if not header:
        return None
    value = header.strip()
    if value.isascii() and value.isdecimal():
        return min(float(value), 2**53 - 1)
    try:
        at = parsedate_to_datetime(value)
        if at.tzinfo:
            return max(0, at.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def _capacity(data: dict, message: str) -> bool:
    if data.get("code") not in ("LIMIT_EXCEEDED", "SANDBOX_CAPACITY_EXHAUSTED"):
        return False
    if "retryable" in data:
        return data["retryable"] is True
    # Older hosts used LIMIT_EXCEEDED for both full slots and hard quotas.
    return data["code"] == "SANDBOX_CAPACITY_EXHAUSTED" or message in (
        "All sandbox slots are in use. Try again shortly.",
        "No sandbox capacity became available in time. Try again shortly.",
        "32 sandboxes run already, the most at once. Delete one first.",
    )


def refusal(status: int, body: bytes, retry_after: str | None, redact: Callable[[str], str] = str) -> SandboxError:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    message = data.get("message")
    if not isinstance(message, str) or not message:
        message = f"VMPal answered {status}."
    kind = CapacityError if status == 429 and _capacity(data, message) else _STATUS_ERRORS.get(status, SandboxError)
    return kind(redact(message), status,
                code=redact(data["code"]) if isinstance(data.get("code"), str) else None,
                trace_id=redact(data["trace_id"]) if isinstance(data.get("trace_id"), str) else None,
                retry_after=_retry_after(retry_after))
