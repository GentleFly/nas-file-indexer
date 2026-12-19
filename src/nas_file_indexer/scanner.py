from __future__ import annotations

import errno
import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .config import is_path_excluded


@dataclass(frozen=True)
class TreeEntry:
    rel_path: str
    is_dir: bool
    size: int | None
    mtime_ns: int
    ctime_ns: int = 0
    inode: int = 0
    device: int = 0


ErrorHandler = Callable[[OSError], None]


def invalid_path_reason(path: str) -> str | None:
    """Return why a path/name cannot be represented safely in both indexes."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return "path is not valid UTF-8"
    if "\n" in path or "\r" in path:
        return "path contains a newline or carriage return"
    if "\0" in path:
        return "path contains a NUL byte"
    return None


def scan_tree(
    root: Path,
    excludes: tuple[str, ...] = (),
    on_error: ErrorHandler | None = None,
    exclude_paths: tuple[str, ...] = (),
) -> Iterator[TreeEntry]:
    """Yield directory entries under *root* in deterministic name order.

    Symlinks are not followed and are omitted from the result. Exclude patterns
    are matched against each entry's basename using fnmatch. Unreadable
    directories/files are reported through *on_error* and skipped.
    """

    def excluded(name: str) -> bool:
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in excludes)

    def report(exc: OSError) -> None:
        if on_error is not None:
            on_error(exc)

    def open_directory(directory: Path, prefix: str) -> list[object] | None:
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda item: item.name)
        except OSError as exc:
            if exc.filename is None:
                exc.filename = str(directory)
            report(exc)
            return None
        return [entries, prefix, 0]

    root_frame = open_directory(root, "")
    if root_frame is None:
        return
    stack = [root_frame]
    while stack:
        frame = stack[-1]
        entries, prefix, index = frame
        if index >= len(entries):
            stack.pop()
            continue
        entry = entries[index]
        frame[2] = index + 1
        reason = invalid_path_reason(entry.name)
        if reason:
            report(OSError(errno.EILSEQ, reason, str(Path(entry.path))))
            continue
        if excluded(entry.name):
            continue
        rel_path = f"{prefix}/{entry.name}" if prefix else entry.name
        if is_path_excluded(rel_path, exclude_paths):
            continue
        try:
            if entry.is_symlink():
                continue
            stat_result = entry.stat(follow_symlinks=False)
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            report(exc)
            continue

        if is_dir:
            yield TreeEntry(
                rel_path,
                True,
                None,
                stat_result.st_mtime_ns,
                stat_result.st_ctime_ns,
                stat_result.st_ino,
                stat_result.st_dev,
            )
            child_frame = open_directory(Path(entry.path), rel_path)
            if child_frame is not None:
                stack.append(child_frame)
        else:
            yield TreeEntry(
                rel_path,
                False,
                stat_result.st_size,
                stat_result.st_mtime_ns,
                stat_result.st_ctime_ns,
                stat_result.st_ino,
                stat_result.st_dev,
            )
