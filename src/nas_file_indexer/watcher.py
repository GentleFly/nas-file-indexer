from __future__ import annotations

import ctypes
import errno
import logging
import os
import select
import struct
from dataclasses import dataclass
from pathlib import Path

from .config import is_safe_relative_path

IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000
IN_DONT_FOLLOW = 0x02000000
IN_ISDIR = 0x40000000
IN_CLOEXEC = 0o2000000
IN_NONBLOCK = 0o4000

WATCH_MASK = (
    IN_CREATE
    | IN_DELETE
    | IN_MOVED_FROM
    | IN_MOVED_TO
    | IN_DELETE_SELF
    | IN_MOVE_SELF
    | IN_ONLYDIR
    | IN_DONT_FOLLOW
)

_EVENT_HEADER = struct.Struct("iIII")
INOTIFY_PROC_DIR = Path("/proc/sys/fs/inotify")
_LIBC = ctypes.CDLL(None, use_errno=True)
_LIBC.inotify_init1.argtypes = [ctypes.c_int]
_LIBC.inotify_init1.restype = ctypes.c_int
_LIBC.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
_LIBC.inotify_add_watch.restype = ctypes.c_int
_LIBC.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
_LIBC.inotify_rm_watch.restype = ctypes.c_int


class WatchError(RuntimeError):
    """Raised when the inotify watcher cannot be initialized."""


def inotify_watch_limit() -> int | None:
    """Return the kernel per-user inotify watch limit when available."""
    try:
        raw = (INOTIFY_PROC_DIR / "max_user_watches").read_text(encoding="ascii")
        return int(raw.strip())
    except (OSError, ValueError):
        return None


def _inotify_add_watch(fd: int, actual: Path) -> int:
    wd = _LIBC.inotify_add_watch(
        fd,
        os.fsencode(str(actual)),
        ctypes.c_uint32(WATCH_MASK),
    )
    if wd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return int(wd)


@dataclass(frozen=True)
class InotifyEvent:
    wd: int
    mask: int
    cookie: int
    name: str
    rel_path: str | None


class InotifyWatcher:
    """Recursive directory watcher using only namespace inotify events."""

    def __init__(
        self,
        root: Path,
        logger: logging.Logger,
        *,
        max_watches: int | None = None,
    ) -> None:
        self.root = root
        self.log = logger
        self.max_watches = max_watches
        self.fd = _LIBC.inotify_init1(IN_CLOEXEC | IN_NONBLOCK)
        if self.fd < 0:
            err = ctypes.get_errno()
            raise WatchError(f"inotify_init1 failed: {os.strerror(err)}")
        self.wd_to_rel: dict[int, str] = {}
        self.rel_to_wd: dict[str, int] = {}
        self.broken = False
        self.limit_reached = False

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            finally:
                self.fd = -1
        self.wd_to_rel.clear()
        self.rel_to_wd.clear()
        self.limit_reached = False

    def add_watch(self, rel_path: str) -> int | None:
        if self.fd < 0 or self.broken:
            return None
        if not is_safe_relative_path(rel_path):
            self.log.warning("inotify_add_watch skipped unsafe path: %r", rel_path)
            return None
        existing = self.rel_to_wd.get(rel_path)
        if existing is not None:
            return existing
        if self.limit_reached:
            return None
        if self.max_watches is not None and len(self.rel_to_wd) >= self.max_watches:
            self.limit_reached = True
            self.log.warning(
                "inotify watch budget reached for %s (%d watch(es)); relying on "
                "periodic reconciliation for additional directories",
                self.root,
                self.max_watches,
            )
            return None

        actual = self.root / rel_path if rel_path else self.root
        try:
            wd = _inotify_add_watch(self.fd, actual)
        except OSError as exc:
            err = exc.errno
            if err in {errno.ENOSPC, errno.EMFILE, errno.ENOMEM}:
                self.limit_reached = True
                self.log.warning(
                    "inotify watch limit reached for %s (%s); keeping %d existing watch(es) "
                    "and relying on periodic reconciliation for unwatched directories "
                    "(raise fs.inotify.max_user_watches for full live updates)",
                    self.root,
                    exc,
                    len(self.rel_to_wd),
                )
            else:
                self.log.warning(
                    "inotify_add_watch(%s) failed: %s",
                    actual,
                    os.strerror(err) if err is not None else str(exc),
                )
            return None

        old_rel = self.wd_to_rel.get(wd)
        if old_rel is not None and old_rel != rel_path:
            self.rel_to_wd.pop(old_rel, None)
        self.wd_to_rel[wd] = rel_path
        self.rel_to_wd[rel_path] = wd
        return wd

    def remove_watch(self, rel_path: str) -> None:
        wd = self.rel_to_wd.pop(rel_path, None)
        if wd is None:
            return
        if self.wd_to_rel.get(wd) == rel_path:
            self.wd_to_rel.pop(wd, None)
        if self.fd >= 0:
            _LIBC.inotify_rm_watch(self.fd, wd)

    def remove_tree(self, rel_path: str) -> None:
        if not rel_path:
            to_remove = list(self.rel_to_wd)
        else:
            prefix = rel_path + "/"
            to_remove = [
                rel
                for rel in list(self.rel_to_wd)
                if rel == rel_path or rel.startswith(prefix)
            ]
        for rel in sorted(to_remove, key=lambda item: item.count("/"), reverse=True):
            self.remove_watch(rel)

    def forget_wd(self, wd: int) -> None:
        rel = self.wd_to_rel.pop(wd, None)
        if rel is not None and self.rel_to_wd.get(rel) == wd:
            self.rel_to_wd.pop(rel, None)

    def forget_rel(self, rel_path: str) -> None:
        wd = self.rel_to_wd.pop(rel_path, None)
        if wd is not None and self.wd_to_rel.get(wd) == rel_path:
            self.wd_to_rel.pop(wd, None)

    def poll(self, timeout: float) -> list[InotifyEvent]:
        if self.fd < 0 or self.broken:
            return []
        try:
            ready, _, _ = select.select([self.fd], [], [], timeout)
        except (OSError, ValueError) as exc:
            self.log.warning("inotify select failed: %s", exc)
            self.broken = True
            return []
        if not ready:
            return []

        events: list[InotifyEvent] = []
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            except OSError as exc:
                self.log.warning("inotify read failed: %s", exc)
                self.broken = True
                break
            if not data:
                break
            offset = 0
            while offset + _EVENT_HEADER.size <= len(data):
                wd, mask, cookie, name_len = _EVENT_HEADER.unpack_from(data, offset)
                offset += _EVENT_HEADER.size
                raw_name = data[offset : offset + name_len]
                offset += name_len
                name = ""
                if raw_name:
                    name = os.fsdecode(raw_name.split(b"\0", 1)[0])
                if mask & IN_Q_OVERFLOW:
                    events.append(InotifyEvent(wd, mask, cookie, "", None))
                    continue
                rel = self.wd_to_rel.get(wd)
                if rel is None:
                    continue
                events.append(InotifyEvent(wd, mask, cookie, name, rel))
        return events
