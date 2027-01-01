"""Port mappings, preview credentials and Linux image metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ._client import Client, SandboxError


@dataclass(frozen=True)
class SystemMetrics:
    """CPU utilization is a fraction of total CPU capacity, from 0 to 1."""

    timestamp: str
    cpu_count: int
    cpu_utilization: float
    memory_usage_bytes: int
    memory_total_bytes: int
    disk_usage_bytes: int
    disk_total_bytes: int


@dataclass(frozen=True)
class PreviewEndpoint:
    port: int
    url: str
    public: bool
    created_at: str


@dataclass(frozen=True)
class PreviewLink:
    url: str = field(repr=False)
    token: str = field(repr=False)


@dataclass(frozen=True)
class SignedPreviewLink(PreviewLink):
    expires_at: str


def _endpoint(data: dict[str, Any]) -> PreviewEndpoint:
    return PreviewEndpoint(data["port"], data["url"], data["public"], data["created_at"])


def _require(toolbox: str | None) -> str:
    if not toolbox:
        raise SandboxError("Use a Linux image sandbox with a Settings or Fleet key for metrics and previews.")
    return toolbox


def get_metrics(client: Client, toolbox: str | None) -> SystemMetrics:
    data = client.call("GET", _require(toolbox) + "/system/metrics", again=True)
    return SystemMetrics(data["timestamp"], data["cpuCount"], data["cpuUtilization"],
                         data["memoryUsageBytes"], data["memoryTotalBytes"],
                         data["diskUsageBytes"], data["diskTotalBytes"])


class Ports:
    def __init__(self, client: Client, path: str, toolbox: str | None) -> None:
        self._client = client
        self._path = path
        self._toolbox = toolbox

    def _port(self, port: int) -> str:
        _require(self._toolbox)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise SandboxError("Port must be an integer between 1 and 65535.")
        return f"{self._path}/ports/{port}"

    def expose(self, port: int, *, public: bool = False) -> PreviewEndpoint:
        """Expose a port privately by default, even if it was previously public."""
        if not isinstance(public, bool):
            raise SandboxError("public must be a boolean.")
        return _endpoint(self._client.call("PUT", self._port(port), body={"public": public}))

    def list(self) -> list[PreviewEndpoint]:
        _require(self._toolbox)
        page = self._client.call("GET", self._path + "/ports", again=True)
        return [_endpoint(item) for item in page["ports"]]

    def list_listening(self) -> list[int]:
        """List TCP listeners, including services without preview mappings."""
        raw = self._client.call("GET", _require(self._toolbox) + "/port", again=True)
        ports = raw.get("ports") if isinstance(raw, dict) else None
        if not isinstance(ports, list) or any(type(p) is not int or not 1 <= p <= 65535 for p in ports):
            raise SandboxError("Invalid listening port list.")
        return ports

    def is_in_use(self, port: int) -> bool:
        """Check whether a TCP listener is running in the sandbox."""
        self._port(port)
        raw = self._client.call("GET", f"{self._toolbox}/port/{port}/in-use", again=True)
        if not isinstance(raw, dict) or type(raw.get("isInUse")) is not bool:
            raise SandboxError("Invalid listening port response.")
        return raw["isInUse"]

    def get(self, port: int) -> PreviewEndpoint:
        return _endpoint(self._client.call("GET", self._port(port), again=True))

    def unexpose(self, port: int) -> None:
        """Remove the mapping. Revoke signed links separately."""
        self._client.call("DELETE", self._port(port))

    def preview_link(self, port: int) -> PreviewLink:
        """Send token as x-daytona-preview-token. An existing public port stays public."""
        data = self._client.call("POST", self._port(port) + "/preview-url")
        return PreviewLink(data["url"], data["token"])

    def signed_preview_link(self, port: int, *, expires_in_seconds: int = 60) -> SignedPreviewLink:
        """Anyone holding the URL can use it until it expires or is revoked."""
        if (isinstance(expires_in_seconds, bool) or not isinstance(expires_in_seconds, int)
                or not 1 <= expires_in_seconds <= 604800):
            raise SandboxError("Preview lifetime must be 1 to 604800 whole seconds.")
        data = self._client.call("POST", self._port(port) + "/signed-preview-urls",
                                 body={"expires_in_seconds": expires_in_seconds})
        return SignedPreviewLink(data["url"], data["token"], data["expires_at"])

    def revoke_signed_preview_links(self) -> None:
        """Revoke all signed preview links for this sandbox."""
        _require(self._toolbox)
        self._client.call("POST", self._path + "/signed-preview-urls/revoke")
