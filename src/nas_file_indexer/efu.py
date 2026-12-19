from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from typing import Iterable, TextIO

from .scanner import TreeEntry

EFU_HEADER = ("Filename", "Size", "Date Modified")


def format_timestamp(mtime_ns: int) -> str:
    """Format an mtime as an ISO 8601 UTC timestamp accepted by Everything.

    Out-of-range/corrupt filesystem timestamps yield an empty optional column
    instead of aborting the whole index publication.
    """
    seconds = int(mtime_ns) // 1_000_000_000
    try:
        moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def format_efu_path(prefix: str, rel_path: str, is_dir: bool) -> str:
    """Join a Windows/UNC prefix with a POSIX relative path."""
    cleaned_prefix = prefix.rstrip("\\/")
    windows_rel = rel_path.replace("/", "\\")
    path = f"{cleaned_prefix}\\{windows_rel}" if cleaned_prefix else windows_rel
    if is_dir and not path.endswith("\\"):
        path += "\\"
    return path


def efu_row(entry: TreeEntry, prefix: str) -> tuple[str, str, str]:
    """Return the three EFU columns for a scanned entry."""
    filename = format_efu_path(prefix, entry.rel_path, entry.is_dir)
    size = "" if entry.is_dir or entry.size is None else str(entry.size)
    return filename, size, format_timestamp(entry.mtime_ns)


def write_efu(entries: Iterable[TreeEntry], stream: TextIO, prefix: str) -> None:
    """Write an Everything File List (EFU) CSV document to *stream*."""
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(EFU_HEADER)
    for entry in entries:
        writer.writerow(efu_row(entry, prefix))


def render_efu(entries: Iterable[TreeEntry], prefix: str, *, filename_only: bool = False) -> str:
    """Render an EFU document into a string (useful for tests and small lists)."""
    buffer = io.StringIO(newline="")
    if filename_only:
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(("Filename",))
        for entry in entries:
            writer.writerow([format_efu_path(prefix, entry.rel_path, entry.is_dir)])
    else:
        write_efu(entries, buffer, prefix)
    return buffer.getvalue()
