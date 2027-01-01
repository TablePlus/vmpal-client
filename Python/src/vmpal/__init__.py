"""Run sandboxes from Linux images or existing VMs locally or through VMPal Fleet.

    from vmpal import Sandbox

    with Sandbox.create("node:22", network="internet") as box:
        box.files.upload("./app", "/workspace")
        result = box.exec(["npm", "test"])
        box.files.download("/workspace/reports", "./reports")
"""

from ._client import SandboxError, VMPalNotRunning
from ._code import CodeError, CodeLanguage, CodeOutput, CodeResult, CodeSession
from ._files import (BulkReadResult, BulkWriteResult, FileEvent, FileInfo, FileMatch, FileWatch,
                     GlobResult, GrepResult, WrittenFile)
from ._git import Git, GitCommit, GitCommitResult, GitFileStatus, GitStatus
from ._lifecycle import Image, Volume, VolumeMount
from ._pool import SandboxPool
from ._preview import Ports, PreviewEndpoint, PreviewLink, SignedPreviewLink, SystemMetrics
from ._pty import PTY, PTYChunk, PTYExit
from ._sandbox import Command, CommandFailed, Computer, Files, Result, Sandbox

__all__ = [
    "BulkReadResult", "BulkWriteResult", "CodeError", "CodeLanguage", "CodeOutput", "CodeResult",
    "CodeSession", "Command", "CommandFailed", "Computer", "FileEvent", "FileInfo", "FileMatch",
    "FileWatch", "Files", "Git", "GitCommit", "GitCommitResult", "GitFileStatus", "GitStatus",
    "GlobResult", "GrepResult", "Image",
    "PTY", "PTYChunk", "PTYExit", "Ports", "PreviewEndpoint", "PreviewLink", "Result", "Sandbox",
    "SandboxError", "SandboxPool", "SignedPreviewLink", "SystemMetrics", "VMPalNotRunning", "Volume",
    "VolumeMount", "WrittenFile",
]
