from __future__ import annotations

import io
import os
import shutil
import stat
import tarfile
from pathlib import Path
from typing import Callable, Iterator

from ._client import CHUNK, SandboxError


class _Writer(io.RawIOBase):
    def __init__(self, write: Callable[[bytes], None]):
        self._write = write
        self._failed = False

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:  # type: ignore[override]
        # tarfile can flush the failed buffer again while unwinding an exception.
        if not self._failed:
            try:
                self._write(bytes(data))
            except BaseException:
                self._failed = True
                raise
        return len(data)


class _Reader(io.RawIOBase):
    def __init__(self, chunks: Iterator[bytes]):
        self._chunks = chunks
        self._left = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:  # type: ignore[override]
        while not self._left:
            chunk = next(self._chunks, None)
            if chunk is None:
                return 0
            self._left = chunk
        count = min(len(buffer), len(self._left))
        buffer[:count] = self._left[:count]
        self._left = self._left[count:]
        return count


def pack(source: Path, name: str, write: Callable[[bytes], None]) -> None:
    """source as name, or with "" a folder's contents. Links stay links."""
    def kept(member: tarfile.TarInfo):
        if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
            return None
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        return member

    with tarfile.open(fileobj=_Writer(write), mode="w|", format=tarfile.GNU_FORMAT, bufsize=CHUNK) as archive:  # type: ignore[call-overload]
        # Without an entry for the folder itself: it would give one that's there already, such as /etc, its owner and mode.
        for item in [source] if name else sorted(source.iterdir()):
            archive.add(item, arcname=name or item.name, filter=kept)


def _refuse(name: str) -> SandboxError:
    return SandboxError(f"The sandbox's archive has a name that leads outside it: {name!r}. Nothing was copied.")


def _place(folder: Path, name: str) -> Path:
    """Where name goes under folder, its folders made, never through a link."""
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if name.startswith("/") or ".." in parts or any(os.sep in part or "\0" in part or (os.altsep or "/") in part for part in parts):
        raise _refuse(name)
    place = folder
    for part in parts[:-1]:
        place = place / part
        try:
            mode = place.lstat().st_mode
        except FileNotFoundError:
            place.mkdir()
            continue
        if not stat.S_ISDIR(mode):
            raise _refuse(name)
    return place / parts[-1] if parts else place


def unpack(chunks: Iterator[bytes], folder: Path) -> None:
    """Into folder, which is new and empty. The archive comes from the sandbox: nothing in it is trusted."""
    folders: list[tuple[Path, int]] = []
    try:
        with tarfile.open(fileobj=_Reader(chunks), mode="r|", bufsize=CHUNK) as archive:  # type: ignore[call-overload]
            for member in archive:
                place = _place(folder, member.name)
                try:
                    if member.isdir():
                        if not place.is_symlink() and place.is_dir():
                            pass
                        else:
                            place.mkdir()
                        folders.append((place, member.mode & 0o777))
                    elif member.issym():
                        place.symlink_to(member.linkname)
                    elif member.islnk():
                        source = _place(folder, member.linkname)
                        if not stat.S_ISREG(source.lstat().st_mode):
                            raise _refuse(member.linkname)
                        shutil.copy2(source, place, follow_symlinks=False)
                    elif member.isreg():
                        content = archive.extractfile(member)
                        assert content is not None
                        with open(place, "xb") as file:
                            shutil.copyfileobj(content, file, CHUNK)
                        os.chmod(place, member.mode & 0o777)
                        os.utime(place, (member.mtime, member.mtime))
                except FileExistsError as error:
                    raise SandboxError(f"{member.name} differs only in case from another name, and this drive doesn't tell them apart: "
                                       "nothing was copied.") from error
        for _ in chunks:  # Past the archive's end, so a cut answer is found out
            pass
    except (tarfile.TarError, EOFError) as error:
        raise SandboxError(f"The sandbox's archive was damaged: {error}. Nothing was copied.") from error
    for place, mode in reversed(folders):
        os.chmod(place, mode | 0o700)


def _kind(path: Path) -> str:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return ""
    return "folder" if stat.S_ISDIR(mode) else "link" if stat.S_ISLNK(mode) else "file"


def _check(item: Path, target: Path) -> None:
    kind, there = _kind(item), _kind(target)
    if kind == "folder" and there == "folder":
        for child in item.iterdir():
            _check(child, target / child.name)
    elif there and (kind == "folder" or there == "folder"):
        # A link there could be an earlier download's, leading anywhere on this computer.
        raise SandboxError(f"{target} is a {there} on this computer, and a {kind} in the sandbox: nothing was copied.")


def merge(item: Path, target: Path) -> None:
    """Moves item to target: folders are merged, files and links replaced, nothing else removed."""
    _check(item, target)
    _merge(item, target)


def _merge(item: Path, target: Path) -> None:
    if _kind(item) == "folder" and _kind(target) == "folder":
        for child in list(item.iterdir()):
            _merge(child, target / child.name)
    else:
        os.replace(item, target)
