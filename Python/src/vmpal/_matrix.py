"""Parallel tests on disposable Linux images and VM clones."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Sequence

from ._client import SandboxError

if TYPE_CHECKING:
    from ._sandbox import Result, _Operations


@dataclass(frozen=True)
class MatrixTarget:
    name: str
    image: str | None = None
    vm: str | None = None
    computer: str | None = None
    source_location: str | None = None
    command: Sequence[str] | None = field(default=None, repr=False)
    cwd: str | None = None


@dataclass(frozen=True)
class MatrixResult:
    name: str
    sandbox_id: str | None = None
    result: Result | None = field(default=None, repr=False)
    error: Exception | None = field(default=None, repr=False)
    cleanup_error: Exception | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return self.result is not None and self.result.ok and self.error is None and self.cleanup_error is None


def run_matrix(client: _Operations, command: Sequence[str], targets: Sequence[MatrixTarget],
               parallelism: int, timeout: int) -> list[MatrixResult]:
    if (type(parallelism) is not int or not 1 <= parallelism <= 16
            or type(timeout) is not int or timeout <= 0 or not targets):
        raise SandboxError("Specify targets, 1 to 16 workers and a positive command timeout.")
    jobs = []
    seen: set[str] = set()
    for target in targets:
        if (not isinstance(target, MatrixTarget) or not target.name.strip() or target.name in seen
                or (target.vm is None) == (target.image is None)
                or not (target.vm or target.image or "").strip()
                or (target.image is not None and (target.computer is not None or target.source_location is not None))):
            raise SandboxError("Use a unique name and exactly one image or VM. Only VMs take a computer or source location.")
        seen.add(target.name)
        argv = command if target.command is None else target.command
        if (not argv or isinstance(argv, (str, bytes)) or any(not isinstance(a, str) for a in argv)
                or not argv[0].strip()):
            raise SandboxError("Supply a nonempty command argument list.")
        jobs.append((target, tuple(argv)))

    def run(job: tuple[MatrixTarget, tuple[str, ...]]) -> MatrixResult:
        t, argv = job
        box = result = error = cleanup = None
        try:
            if t.vm is not None:
                box = client.create_from_vm(t.vm, computer=t.computer, source_location=t.source_location)
            else:
                box = client.create(t.image or "")
            result = box.exec(argv, cwd=t.cwd, timeout=timeout)
        except Exception as exc:
            error = exc
        finally:
            if box is not None:
                try:
                    box.delete()
                except Exception as exc:
                    cleanup = exc
        return MatrixResult(t.name, box.id if box else None, result, error, cleanup)

    with ThreadPoolExecutor(max_workers=parallelism) as workers:
        return list(workers.map(run, jobs))
