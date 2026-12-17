from __future__ import annotations

import fnmatch
import json
import logging
import os
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .catalog import Catalog, CatalogEntry
from .config import Config, is_path_excluded, normalize_exclude_paths
from .indexer import PublishResult, output_lock, publish_indexes
from .scanner import TreeEntry, scan_tree
from .watcher import (
    IN_DELETE_SELF,
    IN_IGNORED,
    IN_MOVE_SELF,
    IN_Q_OVERFLOW,
    InotifyEvent,
    InotifyWatcher,
    WatchError,
)

SCHEMA_VERSION = "1"


@dataclass(frozen=True)
class IncrementalStats:
    initialized: bool
    changed: bool
    published: bool
    entries: int
    directories: int
    files: int
    duration_seconds: float
    plocate_db: Path | None
    efu_file: Path | None
    scanned_directories: tuple[str, ...] = ()


def _parent_path(rel_path: str) -> str:
    if "/" not in rel_path:
        return ""
    return rel_path.rsplit("/", 1)[0]


def _actual_path(config: Config, rel_path: str) -> Path:
    root = config.source_dir.resolve()
    return root / rel_path if rel_path else root


def _excluded(name: str, excludes: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in excludes)


def _warnings_logger(logger: logging.Logger, warnings: list[int]):
    def on_error(exc: OSError) -> None:
        warnings[0] += 1
        location = exc.filename or "unknown path"
        logger.warning("skipping %s: %s", location, exc.strerror or exc)

    return on_error


def _catalog_entries(catalog: Catalog) -> Iterator[TreeEntry]:
    for entry in catalog.iter_entries():
        yield TreeEntry(
            rel_path=entry.path,
            is_dir=entry.is_dir,
            size=entry.size,
            mtime_ns=entry.mtime_ns,
            ctime_ns=entry.ctime_ns,
        )


def publish_from_catalog(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
) -> PublishResult:
    return publish_indexes(
        config,
        _catalog_entries(catalog),
        logger,
        efu_filename_only=True,
    )


def full_scan_catalog(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
) -> int:
    """Rebuild the SQLite catalog from a complete directory walk."""
    catalog.clear()
    root = config.source_dir.resolve()
    root_stat = os.stat(root)
    catalog.upsert_dir("", None, root_stat.st_mtime_ns, root_stat.st_ctime_ns)

    warnings = [0]
    on_error = _warnings_logger(logger, warnings)
    for entry in scan_tree(
        config.source_dir,
        config.excludes,
        on_error,
        exclude_paths=normalize_exclude_paths(config.exclude_paths),
    ):
        parent = _parent_path(entry.rel_path)
        catalog.upsert_entry(
            CatalogEntry(
                path=entry.rel_path,
                parent=parent,
                is_dir=entry.is_dir,
                size=entry.size,
                mtime_ns=entry.mtime_ns,
                ctime_ns=entry.ctime_ns,
            )
        )
        if entry.is_dir:
            catalog.upsert_dir(entry.rel_path, parent, entry.mtime_ns, entry.ctime_ns)

    catalog.set_meta("source_dir", str(root))
    catalog.set_meta("excludes", json.dumps(list(config.excludes)))
    catalog.set_meta(
        "exclude_paths",
        json.dumps(list(normalize_exclude_paths(config.exclude_paths))),
    )
    catalog.set_meta("schema_version", SCHEMA_VERSION)
    return warnings[0]


def ensure_catalog(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    scanned: list[str] | None = None,
) -> tuple[bool, bool]:
    """Initialize the catalog if needed, otherwise reconcile it.

    Returns (initialized, changed).
    """
    expected_source = str(config.source_dir.resolve())
    expected_excludes = json.dumps(list(config.excludes))
    expected_exclude_paths = json.dumps(list(normalize_exclude_paths(config.exclude_paths)))
    initialized = (
        catalog.get_meta("schema_version") != SCHEMA_VERSION
        or catalog.get_meta("source_dir") != expected_source
        or catalog.get_meta("excludes") != expected_excludes
        or catalog.get_meta("exclude_paths") != expected_exclude_paths
        or catalog.get_dir("") is None
    )
    if initialized:
        with catalog.transaction():
            warnings = full_scan_catalog(catalog, config, logger)
        if warnings:
            logger.warning("catalog initialized with %d warnings", warnings)
        return True, True

    return False, reconcile_tree(catalog, config, logger, scanned=scanned)


def reconcile_tree(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    watcher: InotifyWatcher | None = None,
    scanned: list[str] | None = None,
) -> bool:
    with catalog.transaction():
        return _reconcile_dir(catalog, config, logger, "", watcher, scanned)


def _reconcile_dir(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    rel_path: str,
    watcher: InotifyWatcher | None,
    scanned: list[str] | None = None,
) -> bool:
    actual = _actual_path(config, rel_path)
    try:
        st = os.stat(actual, follow_symlinks=(rel_path == ""))
    except OSError as exc:
        logger.warning("cannot stat %s: %s", actual, exc)
        if rel_path:
            if watcher is not None:
                watcher.remove_tree(rel_path)
            catalog.delete_subtree(rel_path)
            return True
        catalog.clear()
        return True

    if not stat.S_ISDIR(st.st_mode):
        if rel_path:
            if watcher is not None:
                watcher.remove_tree(rel_path)
            catalog.delete_subtree(rel_path)
            return True
        return False

    if watcher is not None:
        watcher.add_watch(rel_path)

    parent = _parent_path(rel_path) if rel_path else None
    changed = False
    if rel_path:
        changed |= catalog.upsert_entry(
            CatalogEntry(
                path=rel_path,
                parent=parent or "",
                is_dir=True,
                size=None,
                mtime_ns=st.st_mtime_ns,
                ctime_ns=st.st_ctime_ns,
            )
        )

    old = catalog.get_dir(rel_path)
    scan = old is None or old.mtime_ns != st.st_mtime_ns or old.ctime_ns != st.st_ctime_ns
    if scan:
        scan_changed, child_dirs, _new_dirs = _scan_directory(
            catalog, config, logger, rel_path, actual, st, watcher, scanned
        )
        changed |= scan_changed
    else:
        child_dirs = catalog.get_child_dirs(rel_path)

    for child in child_dirs:
        changed |= _reconcile_dir(catalog, config, logger, child, watcher, scanned)
    return changed


def _scan_directory(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    rel_path: str,
    actual: Path,
    dir_stat: os.stat_result,
    watcher: InotifyWatcher | None,
    scanned: list[str] | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Rescan direct children of one directory.

    Returns (changed, all_current_child_dirs, newly_discovered_child_dirs).
    """
    try:
        with os.scandir(actual) as iterator:
            raw_entries = sorted(iterator, key=lambda item: item.name)
    except OSError as exc:
        logger.warning("cannot scan %s: %s", actual, exc)
        return False, [], []

    if scanned is not None:
        scanned.append(rel_path)

    current: dict[str, tuple[bool, os.stat_result]] = {}
    normalized_exclude_paths = normalize_exclude_paths(config.exclude_paths)
    for entry in raw_entries:
        if _excluded(entry.name, config.excludes):
            continue
        if entry.is_symlink():
            continue
        rel = f"{rel_path}/{entry.name}" if rel_path else entry.name
        if is_path_excluded(rel, normalized_exclude_paths):
            continue
        try:
            child_stat = entry.stat(follow_symlinks=False)
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            logger.warning("cannot stat %s: %s", entry.path, exc)
            continue
        current[rel] = (is_dir, child_stat)

    old_children = catalog.get_entries_by_parent(rel_path)
    changed = False

    for old_path in sorted(old_children):
        if old_path in current:
            continue
        old_entry = old_children[old_path]
        if old_entry.is_dir:
            if watcher is not None:
                watcher.remove_tree(old_path)
            catalog.delete_subtree(old_path)
        else:
            catalog.delete_entry(old_path)
        changed = True

    child_dirs: list[str] = []
    new_dirs: list[str] = []
    for rel in sorted(current):
        is_dir, child_stat = current[rel]
        old_entry = old_children.get(rel)
        if old_entry is not None and old_entry.is_dir and not is_dir:
            if watcher is not None:
                watcher.remove_tree(rel)
            catalog.delete_subtree(rel)
            old_entry = None
        elif old_entry is not None and not old_entry.is_dir and is_dir:
            old_entry = None

        entry = CatalogEntry(
            path=rel,
            parent=rel_path,
            is_dir=is_dir,
            size=None if is_dir else child_stat.st_size,
            mtime_ns=child_stat.st_mtime_ns,
            ctime_ns=child_stat.st_ctime_ns,
        )
        if catalog.upsert_entry(entry):
            changed = True

        if is_dir:
            child_dirs.append(rel)
            dir_state = catalog.get_dir(rel)
            is_new = old_entry is None or dir_state is None or dir_state.mtime_ns == 0
            if watcher is not None:
                if is_new:
                    # Drop a stale watch mapping if the directory was recreated.
                    watcher.remove_watch(rel)
                watcher.add_watch(rel)
            if is_new:
                # Stub stats force a full scan of the new subtree next.
                if catalog.upsert_dir(rel, rel_path, 0, 0):
                    changed = True
                new_dirs.append(rel)

    parent = _parent_path(rel_path) if rel_path else None
    if catalog.upsert_dir(rel_path, parent, dir_stat.st_mtime_ns, dir_stat.st_ctime_ns):
        changed = True

    return changed, child_dirs, new_dirs


def refresh_dir(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    rel_path: str,
    watcher: InotifyWatcher | None = None,
    scanned: list[str] | None = None,
) -> bool:
    """Refresh one directory after a namespace event."""
    with catalog.transaction():
        return _refresh_dir(catalog, config, logger, rel_path, watcher, scanned)


def _refresh_dir(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    rel_path: str,
    watcher: InotifyWatcher | None,
    scanned: list[str] | None = None,
) -> bool:
    actual = _actual_path(config, rel_path)
    try:
        st = os.stat(actual, follow_symlinks=(rel_path == ""))
    except OSError as exc:
        logger.warning("cannot stat %s: %s", actual, exc)
        if rel_path:
            if watcher is not None:
                watcher.remove_tree(rel_path)
            catalog.delete_subtree(rel_path)
            return True
        catalog.clear()
        return True

    if not stat.S_ISDIR(st.st_mode):
        if rel_path:
            if watcher is not None:
                watcher.remove_tree(rel_path)
            catalog.delete_subtree(rel_path)
            return True
        return False

    if watcher is not None:
        watcher.add_watch(rel_path)

    changed = False
    if rel_path:
        changed |= catalog.upsert_entry(
            CatalogEntry(
                path=rel_path,
                parent=_parent_path(rel_path),
                is_dir=True,
                size=None,
                mtime_ns=st.st_mtime_ns,
                ctime_ns=st.st_ctime_ns,
            )
        )

    scan_changed, _child_dirs, new_dirs = _scan_directory(
        catalog, config, logger, rel_path, actual, st, watcher, scanned
    )
    changed |= scan_changed
    for child in new_dirs:
        changed |= _reconcile_dir(catalog, config, logger, child, watcher, scanned)
    return changed


def process_inotify_events(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    watcher: InotifyWatcher,
    events: list[InotifyEvent],
    scanned: list[str] | None = None,
) -> tuple[bool, bool]:
    """Apply inotify events to the catalog.

    Returns (changed, need_full_reconcile).
    """
    dirty_parents: set[str] = set()
    need_reconcile = False

    for event in events:
        if event.mask & IN_Q_OVERFLOW:
            need_reconcile = True
            continue
        if event.rel_path is None:
            need_reconcile = True
            continue
        if event.mask & IN_IGNORED:
            watcher.forget_wd(event.wd)
            continue
        if event.name:
            dirty_parents.add(event.rel_path)
        if event.mask & (IN_DELETE_SELF | IN_MOVE_SELF):
            parent = _parent_path(event.rel_path)
            dirty_parents.add(parent)
            if event.mask & IN_DELETE_SELF:
                watcher.forget_rel(event.rel_path)

    changed = False
    if need_reconcile:
        changed = reconcile_tree(catalog, config, logger, watcher, scanned)
    else:
        for parent in sorted(dirty_parents):
            changed |= refresh_dir(catalog, config, logger, parent, watcher, scanned)
    return changed, need_reconcile


def _outputs_missing(config: Config) -> bool:
    if not (config.output_dir / config.plocate_name).exists():
        return True
    if config.efu_enabled and not (config.output_dir / config.efu_name).exists():
        return True
    return False


def run_incremental_once(
    config: Config,
    logger: logging.Logger | None = None,
) -> IncrementalStats:
    log = logger or logging.getLogger("nas_file_indexer")
    config.validate()
    started = time.monotonic()
    output_dir = config.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    with output_lock(output_dir / ".nas-file-indexer.lock"):
        catalog = Catalog(output_dir / config.catalog_name)
        try:
            scanned: list[str] = []
            initialized, changed = ensure_catalog(catalog, config, log, scanned=scanned)
            published = False
            plocate_db: Path | None = None
            efu_file: Path | None = None
            if initialized or changed or _outputs_missing(config):
                result = publish_from_catalog(catalog, config, log)
                published = True
                plocate_db = result.plocate_db
                efu_file = result.efu_file

            entries, directories, files = catalog.counts()
            duration = time.monotonic() - started
            stats = IncrementalStats(
                initialized=initialized,
                changed=changed,
                published=published,
                entries=entries,
                directories=directories,
                files=files,
                duration_seconds=duration,
                plocate_db=plocate_db,
                efu_file=efu_file,
                scanned_directories=tuple(scanned),
            )
            log.info(
                "incremental pass: initialized=%s changed=%s published=%s entries=%d "
                "(dirs=%d files=%d) in %.2fs",
                stats.initialized,
                stats.changed,
                stats.published,
                stats.entries,
                stats.directories,
                stats.files,
                stats.duration_seconds,
            )
            return stats
        finally:
            catalog.close()


def _start_watcher(catalog: Catalog, config: Config, logger: logging.Logger) -> InotifyWatcher | None:
    try:
        watcher = InotifyWatcher(config.source_dir.resolve(), logger)
    except WatchError as exc:
        logger.warning("inotify unavailable (%s); using periodic directory reconciliation", exc)
        return None

    for rel_path in catalog.iter_dir_paths():
        watcher.add_watch(rel_path)
        if watcher.broken:
            break
    if watcher.broken:
        logger.warning("inotify watch limit/resource error; falling back to periodic directory reconciliation")
        watcher.close()
        return None
    return watcher


def run_incremental_daemon(
    config: Config,
    logger: logging.Logger | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Watch for changes with inotify and reconcile periodically."""
    log = logger or logging.getLogger("nas_file_indexer")
    config.validate()
    stop = stop_event or threading.Event()
    output_dir = config.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    with output_lock(output_dir / ".nas-file-indexer.lock"):
        catalog = Catalog(output_dir / config.catalog_name)
        watcher: InotifyWatcher | None = None
        try:
            initialized, changed = ensure_catalog(catalog, config, log)
            dirty = initialized or changed or _outputs_missing(config)
            if dirty:
                result = publish_from_catalog(catalog, config, log)
                log.info(
                    "published indexes: entries=%d (dirs=%d files=%d) db=%s%s",
                    result.entries,
                    result.directories,
                    result.files,
                    result.plocate_db,
                    f" efu={result.efu_file}" if result.efu_file else "",
                )
                dirty = False

            watcher = _start_watcher(catalog, config, log)
            if watcher is not None:
                # Catch changes that happened while the watches were being installed.
                try:
                    if reconcile_tree(catalog, config, log, watcher):
                        dirty = True
                except Exception:
                    log.exception("initial watcher reconciliation failed")
                if watcher.broken:
                    watcher.close()
                    watcher = None
                    log.warning("inotify watcher became unavailable; using periodic reconciliation")
            log.info(
                "incremental daemon started: watcher=%s interval=%.0fs publish_delay=%.1fs entries=%d",
                "inotify" if watcher is not None else "reconcile-only",
                config.interval_seconds,
                config.publish_delay_seconds,
                catalog.counts()[0],
            )

            next_reconcile = time.monotonic() + config.interval_seconds
            publish_at = (
                time.monotonic() + config.publish_delay_seconds
                if dirty
                else None
            )

            while not stop.is_set():
                now = time.monotonic()
                if watcher is not None:
                    timeout = max(0.0, min(1.0, next_reconcile - now))
                    if dirty and publish_at is not None:
                        timeout = max(0.0, min(timeout, publish_at - now))
                    events = watcher.poll(timeout)
                    if events:
                        changed, _ = process_inotify_events(catalog, config, log, watcher, events)
                        if changed:
                            dirty = True
                            publish_at = time.monotonic() + config.publish_delay_seconds
                        if watcher.broken:
                            log.warning("inotify watcher stopped working; using periodic reconciliation")
                            watcher.close()
                            watcher = None
                            if dirty and publish_at is None:
                                publish_at = time.monotonic()
                else:
                    now = time.monotonic()
                    remaining = max(0.0, next_reconcile - now)
                    sleep_for = min(remaining, 1.0) if remaining > 0 else 0.0
                    if sleep_for > 0 and stop.wait(sleep_for):
                        break

                if stop.is_set():
                    break

                now = time.monotonic()
                if now >= next_reconcile:
                    try:
                        changed = reconcile_tree(catalog, config, log, watcher)
                    except Exception:
                        log.exception("periodic reconciliation failed")
                        changed = False
                    next_reconcile = time.monotonic() + config.interval_seconds
                    if changed:
                        dirty = True
                        publish_at = time.monotonic() + config.publish_delay_seconds
                    if watcher is not None and watcher.broken:
                        log.warning("inotify watcher stopped working; using periodic reconciliation")
                        watcher.close()
                        watcher = None

                if dirty and publish_at is not None and time.monotonic() >= publish_at:
                    try:
                        result = publish_from_catalog(catalog, config, log)
                    except Exception:
                        log.exception("publishing indexes failed; will retry")
                        publish_at = time.monotonic() + config.publish_delay_seconds
                    else:
                        log.info(
                            "published indexes: entries=%d (dirs=%d files=%d) db=%s%s",
                            result.entries,
                            result.directories,
                            result.files,
                            result.plocate_db,
                            f" efu={result.efu_file}" if result.efu_file else "",
                        )
                        dirty = False
                        publish_at = None

            if dirty:
                try:
                    result = publish_from_catalog(catalog, config, log)
                    log.info(
                        "published indexes on shutdown: entries=%d db=%s",
                        result.entries,
                        result.plocate_db,
                    )
                except Exception:
                    log.exception("final publish failed")
        finally:
            if watcher is not None:
                watcher.close()
            catalog.close()
