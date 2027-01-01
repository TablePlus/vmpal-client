from __future__ import annotations

import re
from dataclasses import dataclass

from ._client import Client, SandboxError


@dataclass(frozen=True, slots=True)
class DesktopStatus:
    """The X display inherited by new Linux sandbox processes while running."""

    running: bool
    display: str
    width: int
    height: int


def desktop_action(client: Client, path: str, action: str) -> DesktopStatus:
    if not client.keyed or not re.fullmatch(r"/sandboxes/[0-9a-f]{12}", path):
        raise SandboxError("Use a Linux image with a Settings or Fleet key.")
    data = client.call("POST", path + "/computer", body={"action": action})
    if (not isinstance(data, dict) or type(data.get("running")) is not bool
            or (action == "startDesktop" and not data["running"])
            or (action == "stopDesktop" and data["running"])
            or not isinstance(data.get("display"), str) or not re.fullmatch(r":[0-9]{1,5}", data["display"])
            or any(type(data.get(k)) is not int or not 1 <= data[k] <= 65535 for k in ("width", "height"))):
        raise SandboxError("Invalid Linux desktop status.")
    return DesktopStatus(data["running"], data["display"], data["width"], data["height"])
