from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Iterable, TextIO

from .scanner import TreeEntry


class PlocateBuildError(RuntimeError):
    """Raised when plocate-build cannot produce a database."""


def format_plocate_path(prefix: str, rel_path: str) -> str:
    cleaned_prefix = prefix.rstrip("/")
    if cleaned_prefix == "":
        return f"/{rel_path}"
    return f"{cleaned_prefix}/{rel_path}"


def write_plocate_list(entries: Iterable[TreeEntry], stream: TextIO, prefix: str) -> int:
    """Write one target path per line for plocate-build's plaintext mode."""
    count = 0
    for entry in entries:
        stream.write(format_plocate_path(prefix, entry.rel_path) + "\n")
        count += 1
    return count


def build_plocate_db(
    list_path: Path,
    db_path: Path,
    plocate_build: str = "plocate-build",
) -> None:
    """Run plocate-build on a plaintext path list."""
    command = [plocate_build, "-p", "-l", "0", str(list_path), str(db_path)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise PlocateBuildError(f"plocate-build executable not found: {plocate_build}") from exc
    except OSError as exc:
        raise PlocateBuildError(f"failed to run plocate-build: {exc}") from exc

    if result.returncode != 0:
        details = (result.stderr or result.stdout or "").strip()
        raise PlocateBuildError(
            f"plocate-build exited with status {result.returncode}: {details}"
        )
    try:
        db_stat = os.stat(db_path)
    except OSError as exc:
        raise PlocateBuildError(
            f"plocate-build exited successfully but did not produce {db_path}: {exc}"
        ) from exc
    if not stat.S_ISREG(db_stat.st_mode) or db_stat.st_size <= 0:
        raise PlocateBuildError(
            f"plocate-build produced an invalid database at {db_path}"
        )
