"""Run a Git working tree in disposable VMPal sandboxes or isolated VM clones."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import BinaryIO, Sequence

from . import Sandbox, _archive


@dataclass(frozen=True)
class Job:
    name: str
    command: tuple[str, ...]
    vm: str | None = None
    image: str | None = None


def _jobs(args: argparse.Namespace) -> list[Job]:
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if args.matrix:
        if command or args.vm or args.image:
            raise ValueError("Use a matrix alone or specify targets and a command.")
        spec = json.loads(args.matrix.read_text(encoding="utf-8"))
    else:
        spec = {f"vm-{i}": {"vm": vm, "command": command} for i, vm in enumerate(args.vm, 1)}
        spec.update({f"image-{i}": {"image": image, "command": command} for i, image in enumerate(args.image, 1)})
    if not isinstance(spec, dict) or not spec:
        raise ValueError("Specify --vm, --image or --matrix.")
    jobs = []
    for name, entry in spec.items():
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", name) or not isinstance(entry, dict):
            raise ValueError("Use short job names containing letters, digits, underscores or hyphens.")
        if set(entry) not in ({"vm", "command"}, {"image", "command"}):
            raise ValueError(f"{name} needs a command and exactly one VM or image.")
        target = entry.get("vm", entry.get("image"))
        if not isinstance(target, str) or not target.strip() or target.startswith("-") or "\0" in target:
            raise ValueError(f"Invalid target for {name}.")
        argv = entry["command"]
        if not isinstance(argv, list) or not argv or not argv[0] or not all(
                isinstance(v, str) and "\0" not in v for v in argv):
            raise ValueError(f"{name} needs a command as a list of arguments.")
        jobs.append(Job(name, tuple(argv), entry.get("vm"), entry.get("image")))
    if len({job.name.casefold() for job in jobs}) != len(jobs):
        raise ValueError("Job names must be distinct even on case-insensitive filesystems.")
    return jobs


def _git(root: Path, *args: str, repository: Path | None = None, data: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if repository:
        # Never use an agent's repository, hooks, external filters or global diff drivers.
        env.update(GIT_DIR=str(repository), GIT_WORK_TREE=str(root), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1")
    run = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull, *args],
                         cwd=root, env=env, input=data, capture_output=True)
    if run.returncode:
        raise ValueError(run.stderr.decode(errors="replace").strip() or "Git failed.")
    return run.stdout


def _omit(path: Path, patterns: list[str]) -> bool:
    parts = [part.casefold() for part in path.parts]
    if any(p in {".git", ".ssh", ".aws", ".gnupg", ".kube", ".azure", ".config", ".vmpal"} for p in parts):
        return True
    name = parts[-1]
    if name.startswith(".env.") or name.endswith((".pem", ".key", ".p12", ".pfx")) or name in {
            ".env", ".netrc", "_netrc", ".npmrc", ".pypirc", "id_rsa", "id_ed25519", "id_ecdsa",
            "id_dsa", "credentials.json", ".git-credentials", ".dockerconfigjson", ".gitconfig"}:
        return True
    return any(fnmatch.fnmatchcase(path.as_posix(), pattern) for pattern in patterns)


def _source(root: Path, patterns: list[str]) -> list[Path]:
    if _git(root, "rev-parse", "--show-prefix").strip():
        raise ValueError("Specify the repository root with --project.")
    raw = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    paths = []
    for item in sorted(set(raw.split(b"\0")) - {b""}):
        relative = Path(os.fsdecode(item))
        if _omit(relative, patterns):
            continue
        path = root / relative
        if path.parent.resolve() != path.parent:
            raise ValueError(f"Unexpected parent link for {relative}")
        if path.is_symlink():
            if os.path.isabs(os.readlink(path)) or not path.resolve().is_relative_to(root):
                raise ValueError(f"Exclude the external link {relative} with --exclude.")
        elif path.is_dir():
            raise ValueError(f"Exclude the submodule {relative} or run it as a separate project.")
        elif not path.is_file():
            continue
        paths.append(relative)
    if not paths:
        raise ValueError("No project files to send.")
    return paths


def _snapshot(root: Path, paths: list[Path], source: Path) -> None:
    source.mkdir()
    for rel in paths:
        dest = source / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink() or dest.exists() or dest.parent.resolve() != dest.parent:
            raise ValueError(f"Conflicting project path {rel}")
        shutil.copy(root / rel, dest, follow_symlinks=False)


def _check_output(tree: Path, patterns: list[str]) -> None:
    if not tree.is_dir() or tree.is_symlink():
        raise ValueError("The guest did not return a project directory.")
    # Missing a directory on read would turn all its contents into deletions.
    def fail(error: OSError) -> None:
        raise error

    for current, folders, names in os.walk(tree, followlinks=False, onerror=fail):
        for name in folders + names:
            path = Path(current) / name
            rel = path.relative_to(tree)
            mode = path.lstat().st_mode
            if _omit(rel, patterns):
                if stat.S_ISDIR(mode):
                    folders.remove(name)
                    shutil.rmtree(path)
                else:
                    path.unlink()
            elif stat.S_ISLNK(mode):
                if os.path.isabs(os.readlink(path)) or not path.resolve().is_relative_to(tree):
                    raise ValueError(f"Guest returned an external link at {rel}")
            elif not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
                raise ValueError(f"Unexpected guest file type at {rel}")


def _patch(before: Path, after: Path, repository: Path) -> bytes:
    _git(before, "init", "-q", "--template=", repository=repository)
    _git(before, "add", "-f", "-A", "--", ".", repository=repository)
    tree = _git(before, "write-tree", repository=repository).decode().strip()
    _git(after, "add", "-A", "--", ".", repository=repository)
    return _git(after, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--binary", "--cached", tree,
                "--", repository=repository)


def _vm_args(job: Job, source: Path, returned: Path, seconds: int) -> list[str]:
    if sys.platform != "darwin":
        raise ValueError("Isolated VM matrix runs currently require VMPal for Mac.")
    folder = "vmpal-project-" + os.urandom(6).hex()
    return ["vmpal", "run", str(job.vm), "--isolated", "--in-background",
            "--copy-in", f"{source}/.:{folder}", "--copy-out", f"{folder}/.:{returned}",
            "--cwd", folder, "--timeout", f"{seconds}s", "--", *job.command]


def _image(job: Job, source: Path, returned: Path, log: BinaryIO, args: argparse.Namespace) -> int:
    assert job.image
    if args.daytona:
        return _daytona(job, source, returned, log, args)
    if os.getenv("VMPAL_SANDBOX_URL"):
        raise ValueError("Unset VMPAL_SANDBOX_URL for local workspaces. Use --daytona for remote runs.")
    with Sandbox.create(job.image, network="internet" if args.internet else "off") as box:
        box.files.upload(source, "/workspace/project")
        result = box.exec(job.command, cwd="/workspace/project", timeout=args.timeout)
        log.write((result.stdout + result.stderr).encode())
        box.files.download("/workspace/project", returned)
        return result.exit_code if result.exit_code is not None else 125


def _daytona(job: Job, source: Path, returned: Path, log: BinaryIO, args: argparse.Namespace) -> int:
    from daytona import Daytona

    if not os.getenv("DAYTONA_V2_API_URL") or not os.getenv("DAYTONA_API_KEY"):
        raise ValueError("Specify DAYTONA_V2_API_URL and DAYTONA_API_KEY explicitly.")
    base = "/workspace/project"
    archive = returned.parent / "project.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(source, arcname=".")
    with Daytona() as client:
        network = {} if args.internet else {"network_policy": {"block_all": True}}
        box = client.v2.create(job.image, **network)
        try:
            if box.state != "started":
                box.wait(timeout=240)
            box.fs.mkdir(base)
            box.fs.upload_file(archive, "/tmp/in.tar")
            if box.exec(argv=["tar", "-xf", "/tmp/in.tar", "-C", base]).exit_code:
                raise ValueError("The image needs tar to open a workspace.")
            result = box.exec(argv=list(job.command), cwd=base, execution_timeout=args.timeout)
            log.write((result.stdout + result.stderr).encode())
            if box.exec(argv=["tar", "-cf", "/tmp/out.tar", "-C", base, "."]).exit_code:
                raise ValueError("Could not collect the guest's changes.")
            box.fs.download_file("/tmp/out.tar", archive)
        finally:
            box.delete()
    returned.mkdir()
    with archive.open("rb") as stream:
        _archive.unpack(iter(lambda: stream.read(65536), b""), returned)
    return result.exit_code if result.exit_code is not None else 125


def _run(job: Job, source: Path, options: argparse.Namespace, output: Path) -> dict:
    report = {"job": job.name, "target": job.vm or job.image, "exit": 125}
    dest = output / job.name
    dest.mkdir()
    try:
        with tempfile.TemporaryDirectory(prefix="vmpal-job-") as work, (dest / "run.log").open("wb") as log:
            returned = Path(work).resolve() / "returned"
            if job.vm:
                cmd = _vm_args(job, source, returned, options.timeout)
                status = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
            else:
                status = _image(job, source, returned, log, options)
            _check_output(returned, options.exclude)
            patch = _patch(source, returned, returned.parent / "repo")
            (dest / "changes.patch").write_bytes(patch)
            clean = True
            if patch:
                try:
                    _git(options.project, "apply", "--check", "--binary", "-", data=patch)
                except ValueError:
                    clean = False
            report.update(exit=status, changed=bool(patch), applies=clean)
    except Exception as exc:
        report["error"] = str(exc)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", type=Path, default=Path.cwd(), help="Git project root")
    ap.add_argument("--image", action="append", default=[], help="Linux sandbox image, repeatable")
    ap.add_argument("--vm", action="append", default=[], help="Shut-down VM to clone on a Mac, repeatable")
    ap.add_argument("--matrix", type=Path, help="JSON jobs with command arrays and a vm or image each")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--jobs", type=int, default=2, help="Maximum simultaneous targets")
    ap.add_argument("--output", type=Path, help="New directory outside the project for patches, logs and report")
    ap.add_argument("--dry-run", action="store_true", help="List files and targets without running or sending anything")
    ap.add_argument("--exclude", action="append", default=[], metavar="PATTERN", help="Exclude extra paths, repeatable")
    ap.add_argument("--daytona", action="store_true", help="Send image jobs to the configured Daytona v2 endpoint")
    ap.add_argument("--internet", action="store_true", help="Enable internet for Linux images. VM clones use shared networking.")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    options = ap.parse_args(argv)
    try:
        if options.jobs < 1 or not 1 <= options.timeout <= 86400:
            raise ValueError("Specify positive concurrency and a timeout from 1 to 86400 seconds.")
        options.project = options.project.resolve(strict=True)
        jobs = _jobs(options)
        paths = _source(options.project, options.exclude)
        if options.dry_run:
            print(json.dumps({"jobs": [vars(job) for job in jobs], "files": list(map(str, paths))}, indent=2))
            return 0
        if options.output:
            output = options.output.resolve()
            if output.is_relative_to(options.project):
                raise ValueError("Save results outside the project.")
            output.mkdir(mode=0o700, parents=True)
        else:
            output = Path(tempfile.mkdtemp(prefix="vmpal-results-")).resolve()
        with tempfile.TemporaryDirectory(prefix="vmpal-workspace-") as tmp:
            source = Path(tmp).resolve() / "source"
            _snapshot(options.project, paths, source)
            with ThreadPoolExecutor(options.jobs) as pool:
                reports = list(pool.map(lambda job: _run(job, source, options, output), jobs))
        summary = json.dumps({"directory": str(output), "results": reports}, indent=2)
        (output / "results.json").write_text(summary + "\n", encoding="utf-8")
        print(summary)
        return 0 if all(report["exit"] == 0 and report["applies"] for report in reports) else 1
    except (ValueError, OSError) as error:
        ap.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
