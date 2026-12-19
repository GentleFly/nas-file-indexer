from __future__ import annotations

import csv
import fcntl
import logging
import os
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from . import efu, plocate
from .config import Config, Source
from .scanner import TreeEntry, invalid_path_reason, scan_tree


class AlreadyRunningError(RuntimeError):
    """Raised when another indexer process holds the output lock."""


@dataclass(frozen=True)
class SourcedEntry:
    """A scanned or catalog entry paired with its source configuration."""

    source: Source
    entry: TreeEntry


@dataclass(frozen=True)
class RunStats:
    entries: int
    directories: int
    files: int
    warnings: int
    duration_seconds: float
    plocate_db: Path
    efu_file: Path | None


@dataclass(frozen=True)
class PublishResult:
    entries: int
    directories: int
    files: int
    plocate_db: Path
    efu_file: Path | None


@contextmanager
def output_lock(lock_path: Path) -> Iterator[None]:
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(lock_path, flags, 0o644)
    except OSError as exc:
        raise AlreadyRunningError(f"cannot open lock file {lock_path}: {exc}") from exc
    try:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise AlreadyRunningError(f"lock path is not a regular file: {lock_path}")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AlreadyRunningError(f"another indexer is using {lock_path}") from exc
        yield
    finally:
        os.close(fd)


def _chmod_or_warn(path: Path, logger: logging.Logger) -> None:
    """Best-effort chmod for filesystems with restrictive NFSv4 ACL semantics."""
    try:
        os.chmod(path, 0o644)
    except OSError as exc:
        logger.warning("could not chmod %s to 0644: %s; continuing with inherited mode/ACL", path, exc)


TEMP_PREFIX = ".nas-file-indexer-"


def cleanup_stale_temp_dirs(output_dir: Path, logger: logging.Logger) -> None:
    """Remove temporary publication directories left behind by killed runs."""
    if not output_dir.is_dir():
        return
    try:
        entries = list(os.scandir(output_dir))
    except OSError as exc:
        logger.warning("could not list %s to clean stale temporary directories: %s", output_dir, exc)
        return
    for entry in entries:
        if not entry.name.startswith(TEMP_PREFIX):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
                logger.info("removed stale temporary output directory %s", entry.path)
        except OSError as exc:
            logger.warning("could not inspect stale output entry %s: %s", entry.path, exc)


def _fsync_file_or_warn(path: Path, logger: logging.Logger) -> None:
    try:
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
    except OSError as exc:
        logger.warning("could not fsync %s: %s", path, exc)


def _fsync_directory_or_warn(path: Path, logger: logging.Logger) -> None:
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(path, flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        logger.warning("could not fsync output directory %s: %s", path, exc)


def publish_indexes(
    config: Config,
    entries: Iterable[TreeEntry | SourcedEntry],
    logger: logging.Logger,
    *,
    efu_filename_only: bool = False,
) -> PublishResult:
    """Write the given entries to plocate.db and files.efu atomically.

    Plain ``TreeEntry`` items are assigned to the first configured source.
    Multi-source callers pass ``SourcedEntry`` so each tree keeps its own
    client-facing path prefixes.
    """
    output_dir = config.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=".nas-file-indexer-", dir=output_dir))
    try:
        list_path = temp_dir / "plocate.list"
        db_path = temp_dir / config.plocate_name
        efu_path: Path | None = temp_dir / config.efu_name if config.efu_enabled else None
        default_source = config.get_sources()[0]

        entry_count = 0
        directories = 0
        files = 0

        try:
            efu_stream = None
            efu_csv = None
            if efu_path is not None:
                efu_stream = efu_path.open("w", encoding="utf-8", newline="")
                efu_csv = csv.writer(efu_stream, lineterminator="\n")
                if efu_filename_only:
                    efu_csv.writerow(("Filename",))
                else:
                    efu_csv.writerow(efu.EFU_HEADER)
            with list_path.open("w", encoding="utf-8", newline="\n") as list_stream:
                for item in entries:
                    if isinstance(item, SourcedEntry):
                        source = item.source
                        entry = item.entry
                    else:
                        source = default_source
                        entry = item
                    reason = invalid_path_reason(entry.rel_path)
                    if reason:
                        logger.warning("skipping %s: %s", entry.rel_path, reason)
                        continue
                    entry_count += 1
                    if entry.is_dir:
                        directories += 1
                    else:
                        files += 1
                    list_stream.write(
                        plocate.format_plocate_path(source.plocate_prefix, entry.rel_path) + "\n"
                    )
                    if efu_csv is not None:
                        if source.efu_relative:
                            efu_prefix = source.efu_relative_prefix.strip().replace("/", "\\")
                        else:
                            efu_prefix = source.efu_prefix
                        if efu_filename_only:
                            efu_csv.writerow([efu.format_efu_path(efu_prefix, entry.rel_path, entry.is_dir)])
                        else:
                            efu_csv.writerow(efu.efu_row(entry, efu_prefix))
        finally:
            if efu_stream is not None:
                efu_stream.close()

        _fsync_file_or_warn(list_path, logger)
        plocate.build_plocate_db(list_path, db_path, config.plocate_build)
        _fsync_file_or_warn(db_path, logger)

        final_db = output_dir / config.plocate_name
        _chmod_or_warn(db_path, logger)
        os.replace(db_path, final_db)
        final_efu = None
        if efu_path is not None:
            final_efu = output_dir / config.efu_name
            _fsync_file_or_warn(efu_path, logger)
            _chmod_or_warn(efu_path, logger)
            os.replace(efu_path, final_efu)
        _fsync_directory_or_warn(output_dir, logger)

        return PublishResult(
            entries=entry_count,
            directories=directories,
            files=files,
            plocate_db=final_db,
            efu_file=final_efu,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def run_once(config: Config, logger: logging.Logger | None = None) -> RunStats:
    """Scan the source tree(s) and atomically publish the configured indexes."""
    log = logger or logging.getLogger("nas_file_indexer")
    config.validate()

    started = time.monotonic()
    output_dir = config.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    lock_path = output_dir / ".nas-file-indexer.lock"

    with output_lock(lock_path):
        cleanup_stale_temp_dirs(output_dir, log)
        warnings = 0

        def on_error(exc: OSError) -> None:
            nonlocal warnings
            warnings += 1
            location = exc.filename or "unknown path"
            log.warning("skipping %s: %s", location, exc.strerror or exc)

        def scan_sources() -> Iterator[SourcedEntry]:
            for source in config.get_sources():
                for entry in scan_tree(
                    source.source_dir,
                    config.effective_excludes(source),
                    on_error,
                    exclude_paths=config.effective_exclude_paths(source),
                ):
                    yield SourcedEntry(source, entry)

        result = publish_indexes(
            config,
            scan_sources(),
            log,
            efu_filename_only=False,
        )

        duration = time.monotonic() - started
        stats = RunStats(
            entries=result.entries,
            directories=result.directories,
            files=result.files,
            warnings=warnings,
            duration_seconds=duration,
            plocate_db=result.plocate_db,
            efu_file=result.efu_file,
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
