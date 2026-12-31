"""Run disposable Linux sandboxes locally or through VMPal Fleet.

    from vmpal import Sandbox

    with Sandbox.create("node:22", network="internet") as box:
        box.files.upload("./app", "/workspace")
        result = box.exec(["npm", "test"])
        box.files.download("/workspace/reports", "./reports")
"""

from ._client import SandboxError, VMPalNotRunning
from ._sandbox import Command, CommandFailed, Files, Result, Sandbox

__all__ = ["Command", "CommandFailed", "Files", "Result", "Sandbox", "SandboxError", "VMPalNotRunning"]
