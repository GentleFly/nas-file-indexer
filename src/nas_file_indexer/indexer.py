from __future__ import annotations

import csv
import fcntl
import logging
import os
import shutil
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from . import efu, plocate
from .config import Config
from .scanner import scan_tree


class AlreadyRunningError(RuntimeError):
    """Raised when another indexer process holds the output lock."""


@dataclass(frozen=True)
class RunStats:
    entries: int
    directories: int
    files: int
    warnings: int
    duration_seconds: float
    plocate_db: Path
    efu_file: Path | None


@contextmanager
def _output_lock(lock_path: Path) -> Iterator[None]:
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AlreadyRunningError(f"another indexer is using {lock_path}") from exc
        yield
    finally:
        os.close(fd)


def run_once(config: Config, logger: logging.Logger | None = None) -> RunStats:
    """Scan the source tree and atomically publish the configured indexes."""
    log = logger or logging.getLogger("nas_file_indexer")
    config.validate()

    started = time.monotonic()
    output_dir = config.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    lock_path = output_dir / ".nas-file-indexer.lock"

    with _output_lock(lock_path):
        temp_dir = Path(tempfile.mkdtemp(prefix=".nas-file-indexer-", dir=output_dir))
        try:
            list_path = temp_dir / "plocate.list"
            db_path = temp_dir / config.plocate_name
            efu_path: Path | None = temp_dir / config.efu_name if config.efu_enabled else None

            entries = 0
            directories = 0
            files = 0
            warnings = 0

            def on_error(exc: OSError) -> None:
                nonlocal warnings
                warnings += 1
                location = exc.filename or "unknown path"
                log.warning("skipping %s: %s", location, exc.strerror or exc)

            efu_stream = None
            efu_csv = None
            if efu_path is not None:
                efu_stream = efu_path.open("w", encoding="utf-8", newline="")
                efu_csv = csv.writer(efu_stream, lineterminator="\n")
                efu_csv.writerow(efu.EFU_HEADER)

            try:
                with list_path.open("w", encoding="utf-8", newline="\n") as list_stream:
                    for entry in scan_tree(config.source_dir, config.excludes, on_error):
                        entries += 1
                        if entry.is_dir:
                            directories += 1
                        else:
                            files += 1
                        list_stream.write(
                            plocate.format_plocate_path(config.plocate_prefix, entry.rel_path) + "\n"
                        )
                        if efu_csv is not None:
                            efu_csv.writerow(efu.efu_row(entry, config.efu_prefix))
            finally:
                if efu_stream is not None:
                    efu_stream.close()

            plocate.build_plocate_db(list_path, db_path, config.plocate_build)

            final_db = output_dir / config.plocate_name
            os.chmod(db_path, 0o644)
            os.replace(db_path, final_db)
            final_efu = None
            if efu_path is not None:
                final_efu = output_dir / config.efu_name
                os.chmod(efu_path, 0o644)
                os.replace(efu_path, final_efu)

            duration = time.monotonic() - started
            stats = RunStats(
                entries=entries,
                directories=directories,
                files=files,
                warnings=warnings,
                duration_seconds=duration,
                plocate_db=final_db,
                efu_file=final_efu,
            )
            log.info(
                "indexed %d entries (%d directories, %d files) in %.2fs; warnings=%d; db=%s%s",
                stats.entries,
                stats.directories,
                stats.files,
                stats.duration_seconds,
                stats.warnings,
                stats.plocate_db,
                f"; efu={stats.efu_file}" if stats.efu_file else "",
            )
            return stats
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
