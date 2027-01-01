"""Run sandboxes from Linux images or existing VMs locally or through VMPal Fleet.

    from vmpal import Sandbox

    with Sandbox.create("node:22", network="internet") as box:
        box.files.upload("./app", "/workspace")
        result = box.exec(["npm", "test"])
        box.files.download("/workspace/reports", "./reports")
"""

from ._build import BuildResult
from ._matrix import MatrixResult, MatrixTarget
from ._client import SandboxError, VMPalNotRunning
from ._errors import (AuthenticationError, BadRequestError, CapacityError, ConflictError, ForbiddenError,
                      NotFoundError, RateLimitError, RequestTimeoutError, ServiceUnavailableError)
from ._code import CodeError, CodeLanguage, CodeOutput, CodeResult, CodeSession
from ._computer import DesktopStep, FailureDiagnostics
from ._linux_desktop import DesktopStatus
from ._files import (BulkReadResult, BulkWriteResult, FileEvent, FileInfo, FileMatch, FileWatch,
                     FileReplaceResult, GlobResult, GrepResult, SignedFileLink, WrittenFile)
from ._git import Git, GitCommit, GitCommitResult, GitFileStatus, GitRemote, GitStatus
from ._hosts import (FleetAuditActionGroup, FleetAuditActionList, FleetAuditEvent, FleetAuditPage,
                     FleetClient, FleetCommandFailed, FleetComputer, FleetError, FleetResult)
from ._lifecycle import Image, Volume, VolumeMount
from ._pool import SandboxPool
from ._preview import Ports, PreviewEndpoint, PreviewLink, SignedPreviewLink, SystemMetrics
from ._pty import PTY, PTYChunk, PTYExit
from ._discovery import SearchPage
from ._policy import (AccessToken, APIKeyInfo, LiveView, MCPEndpoint, NetworkPolicy, NetworkPolicyState, SecretBinding,
                      SecretBindings, ProjectSecret)
from ._process import (Processes, Terminals, ProcessHandle, ShellSession, ProcessInfo, ProcessLogs,
                       ProcessFrame, ProcessLogEvent, ProcessLogStream)
from ._sandbox import Command, CommandFailed, Computer, Files, Result, Sandbox, SandboxClient
from ._recordings import Recording, Recordings

__all__ = [
    "MatrixTarget", "MatrixResult",
    "AuthenticationError", "BadRequestError", "CapacityError", "ConflictError", "ForbiddenError",
    "NotFoundError", "RateLimitError", "RequestTimeoutError", "ServiceUnavailableError",
    "BuildResult", "Recording", "Recordings",
    "AccessToken", "APIKeyInfo", "LiveView", "MCPEndpoint", "NetworkPolicy", "NetworkPolicyState", "SecretBinding",
    "SecretBindings", "ProjectSecret", "Processes", "Terminals", "ProcessHandle", "ShellSession",
    "ProcessInfo", "ProcessLogs", "ProcessFrame", "ProcessLogEvent", "ProcessLogStream", "SearchPage",
    "BulkReadResult", "BulkWriteResult", "CodeError", "CodeLanguage", "CodeOutput", "CodeResult",
    "CodeSession", "Command", "CommandFailed", "Computer", "DesktopStatus", "DesktopStep", "FailureDiagnostics", "FileEvent", "FileInfo", "FileMatch",
    "FileReplaceResult", "FileWatch", "Files", "FleetAuditActionGroup", "FleetAuditActionList",
    "FleetAuditEvent", "FleetAuditPage",
    "FleetClient", "FleetCommandFailed", "FleetComputer", "FleetError", "FleetResult",
    "Git", "GitCommit", "GitCommitResult", "GitFileStatus", "GitRemote", "GitStatus",
    "GlobResult", "GrepResult", "Image",
    "PTY", "PTYChunk", "PTYExit", "Ports", "PreviewEndpoint", "PreviewLink", "Result", "Sandbox", "SandboxClient",
    "SandboxError", "SandboxPool", "SignedFileLink", "SignedPreviewLink", "SystemMetrics", "VMPalNotRunning", "Volume",
    "VolumeMount", "WrittenFile",
]
