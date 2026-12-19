from __future__ import annotations

import errno
import fnmatch
import json
import logging
import os
import select
import stat
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .catalog import Catalog, CatalogEntry
from .config import Config, ConfigError, Source, is_path_excluded, is_safe_relative_path
from .indexer import (
    PublishResult,
    SourcedEntry,
    cleanup_stale_temp_dirs,
    output_lock,
    publish_indexes,
)
from .scanner import TreeEntry, invalid_path_reason, scan_tree
from .watcher import (
    IN_DELETE_SELF,
    IN_IGNORED,
    IN_MOVE_SELF,
    IN_Q_OVERFLOW,
    InotifyEvent,
    InotifyWatcher,
    WatchError,
    inotify_watch_limit,
)

SCHEMA_VERSION = "3"
RECONCILE_RETRY_SECONDS = 60.0

WatcherMap = Mapping[str, InotifyWatcher]
WatcherInput = InotifyWatcher | WatcherMap | None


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


@lru_cache(maxsize=128)
def _resolved_root(path: Path) -> Path:
    return path.resolve()


def _actual_path(source: Source, rel_path: str) -> Path:
    root = _resolved_root(source.source_dir)
    if not is_safe_relative_path(rel_path):
        raise ValueError(f"unsafe relative path in catalog: {rel_path!r}")
    return root / rel_path if rel_path else root


def _excluded(name: str, excludes: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in excludes)


def _warnings_logger(logger: logging.Logger, warnings: list[int]):
    def on_error(exc: OSError) -> None:
        warnings[0] += 1
        location = exc.filename or "unknown path"
        logger.warning("skipping %s: %s", location, exc.strerror or exc)

    return on_error


def _source_specs(config: Config) -> list[dict[str, object]]:
    specs: list[dict[str, object]] = []
    for key, source in config.iter_sources():
        specs.append(
            {
                "key": key,
                "source_dir": str(source.source_dir.resolve()),
                "excludes": list(config.effective_excludes(source)),
                "exclude_paths": list(config.effective_exclude_paths(source)),
            }
        )
    return specs


def _expected_sources_json(config: Config) -> str:
    return json.dumps(_source_specs(config), sort_keys=True, ensure_ascii=False)


def _publish_config(config: Config) -> str:
    data = {
        "plocate_name": config.plocate_name,
        "efu_name": config.efu_name,
        "efu_enabled": config.efu_enabled,
        "sources": [
            {
                "key": key,
                "plocate_prefix": source.plocate_prefix,
                "efu_prefix": source.efu_prefix,
                "efu_relative": source.efu_relative,
                "efu_relative_prefix": source.efu_relative_prefix,
            }
            for key, source in config.iter_sources()
        ],
    }
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def _resolve_source(
    config: Config,
    source: Source | None,
    source_key: str | None,
) -> tuple[str, Source]:
    pairs = config.iter_sources()
    by_key = dict(pairs)
    if source is not None and source_key is not None:
        if source_key not in by_key or by_key[source_key] != source:
            raise ConfigError(f"source {source_key!r} does not match the configured source")
        return source_key, source
    if source_key is not None:
        if source_key not in by_key:
            raise ConfigError(f"unknown source key: {source_key!r}")
        return source_key, by_key[source_key]
    if source is not None:
        matches = [key for key, item in pairs if item == source]
        if len(matches) != 1:
            raise ConfigError("could not resolve a unique source key for the supplied source")
        return matches[0], source
    return pairs[0]


def _watcher_for(watcher: WatcherInput, key: str) -> InotifyWatcher | None:
    if isinstance(watcher, Mapping):
        return watcher.get(key)
    return watcher


def _catalog_entries(catalog: Catalog, source_key: str, source: Source) -> Iterator[SourcedEntry]:
    for entry in catalog.iter_entries(root=source_key):
        yield SourcedEntry(
            source,
            TreeEntry(
                rel_path=entry.path,
                is_dir=entry.is_dir,
                size=entry.size,
                mtime_ns=entry.mtime_ns,
                ctime_ns=entry.ctime_ns,
            ),
        )


def publish_from_catalog(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
) -> PublishResult:
    def entries() -> Iterator[SourcedEntry]:
        for key, source in config.iter_sources():
            yield from _catalog_entries(catalog, key, source)

    return publish_indexes(
        config,
        entries(),
        logger,
        efu_filename_only=True,
    )


def _cleanup_stale_efu(catalog: Catalog, config: Config, logger: logging.Logger) -> None:
    raw = catalog.get_meta("published_config")
    if not raw:
        return
    try:
        old = json.loads(raw)
    except (TypeError, ValueError):
        return
    if not isinstance(old, dict) or not old.get("efu_enabled"):
        return
    old_name = old.get("efu_name")
    if not isinstance(old_name, str):
        return
    if config.efu_enabled and old_name == config.efu_name:
        return
    if not old_name or old_name in {".", ".."} or "/" in old_name or "\\" in old_name:
        logger.warning("ignoring unsafe previous EFU name in catalog metadata: %r", old_name)
        return
    stale = config.output_dir / old_name
    try:
        stale.unlink()
        logger.info("removed stale EFU output %s", stale)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("could not remove stale EFU output %s: %s", stale, exc)


def publish_and_mark(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
) -> PublishResult:
    result = publish_from_catalog(catalog, config, logger)
    _cleanup_stale_efu(catalog, config, logger)
    with catalog.transaction():
        catalog.set_meta("pending_publish", "0")
        catalog.set_meta("published_config", _publish_config(config))
    return result


def full_scan_catalog(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
) -> int:
    """Rebuild the SQLite catalog from complete walks of all sources."""
    catalog.clear()
    warnings = 0
    for key, source in config.iter_sources():
        root = _resolved_root(source.source_dir)
        root_stat = os.stat(root)
        catalog.upsert_dir(
            "",
            None,
            root_stat.st_mtime_ns,
            root_stat.st_ctime_ns,
            inode=root_stat.st_ino,
            device=root_stat.st_dev,
            root=key,
        )
        failed_dirs: set[str] = set()

        def on_error(exc: OSError, root: Path = root, failed_dirs: set[str] = failed_dirs) -> None:
            nonlocal warnings
            warnings += 1
            location = exc.filename or "unknown path"
            logger.warning("skipping %s: %s", location, exc.strerror or exc)
            if exc.filename:
                try:
                    rel = Path(exc.filename).resolve().relative_to(root).as_posix()
                except (OSError, ValueError):
                    return
                if rel == ".":
                    rel = ""
                if rel == "" or (is_safe_relative_path(rel) and invalid_path_reason(rel) is None):
                    failed_dirs.add(rel)

        for entry in scan_tree(
            source.source_dir,
            config.effective_excludes(source),
            on_error,
            exclude_paths=config.effective_exclude_paths(source),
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
                ),
                root=key,
            )
            if entry.is_dir:
                catalog.upsert_dir(
                    entry.rel_path,
                    parent,
                    entry.mtime_ns,
                    entry.ctime_ns,
                    inode=entry.inode,
                    device=entry.device,
                    root=key,
                )
        for rel_path in failed_dirs:
            existing = catalog.get_dir(rel_path, root=key)
            if existing is None:
                continue
            parent = _parent_path(rel_path) if rel_path else None
            catalog.upsert_dir(
                rel_path,
                parent,
                0,
                0,
                inode=existing.inode,
                device=existing.device,
                root=key,
            )

    catalog.set_meta("sources", _expected_sources_json(config))
    catalog.set_meta("pending_publish", "1")
    catalog.set_meta("schema_version", SCHEMA_VERSION)
    return warnings


def ensure_catalog(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    scanned: list[str] | None = None,
    *,
    reconcile: bool = True,
) -> tuple[bool, bool]:
    """Initialize the catalog if needed, otherwise reconcile it.

    Returns (initialized, changed).
    """
    expected_sources = _expected_sources_json(config)
    initialized = (
        catalog.get_meta("schema_version") != SCHEMA_VERSION
        or catalog.get_meta("sources") != expected_sources
        or any(
            catalog.get_dir("", root=key) is None
            for key, _source in config.iter_sources()
        )
    )
    if initialized:
        with catalog.transaction():
            warnings = full_scan_catalog(catalog, config, logger)
        if warnings:
            logger.warning("catalog initialized with %d warnings", warnings)
        return True, True

    changed = reconcile_tree(catalog, config, logger, scanned=scanned) if reconcile else False
    pending = catalog.get_meta("pending_publish") == "1"
    config_changed = catalog.get_meta("published_config") != _publish_config(config)
    if config_changed:
        with catalog.transaction():
            catalog.set_meta("pending_publish", "1")
    return False, changed or pending or config_changed


def reconcile_tree(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    watcher: WatcherInput = None,
    scanned: list[str] | None = None,
) -> bool:
    with catalog.transaction():
        changed = False
        for key, source in config.iter_sources():
            changed |= _reconcile_dir(
                catalog,
                config,
                key,
                source,
                logger,
                "",
                _watcher_for(watcher, key),
                scanned,
            )
        if changed:
            catalog.set_meta("pending_publish", "1")
        return changed


def _reconcile_dir(
    catalog: Catalog,
    config: Config,
    source_key: str,
    source: Source,
    logger: logging.Logger,
    rel_path: str,
    watcher: InotifyWatcher | None,
    scanned: list[str] | None = None,
) -> bool:
    changed = False
    pending = [rel_path]
    while pending:
        current = pending.pop()
        try:
            actual = _actual_path(source, current)
        except ValueError as exc:
            logger.warning("removing unsafe catalog path %r: %s", current, exc)
            catalog.delete_subtree(current, root=source_key)
            changed = True
            continue
        try:
            st = os.stat(actual, follow_symlinks=(current == ""))
        except OSError as exc:
            logger.warning("cannot stat %s: %s", actual, exc)
            if current and exc.errno in (errno.ENOENT, errno.ENOTDIR):
                if watcher is not None:
                    watcher.remove_tree(current)
                catalog.delete_subtree(current, root=source_key)
                changed = True
                continue
            old_state = catalog.get_dir(current, root=source_key)
            if old_state is not None:
                catalog.upsert_dir(
                    current,
                    old_state.parent,
                    0,
                    0,
                    inode=old_state.inode,
                    device=old_state.device,
                    root=source_key,
                )
            continue

        if not stat.S_ISDIR(st.st_mode):
            if current:
                if watcher is not None:
                    watcher.remove_tree(current)
                catalog.delete_subtree(current, root=source_key)
                changed = True
            continue

        old = catalog.get_dir(current, root=source_key)
        if watcher is not None:
            if old is not None and (old.inode != st.st_ino or old.device != st.st_dev):
                watcher.remove_tree(current)
                watcher.remove_watch(current)
            watcher.add_watch(current)

        parent = _parent_path(current) if current else None
        if current:
            old_entry = catalog.get_entry(current, root=source_key)
            catalog.upsert_entry(
                CatalogEntry(
                    path=current,
                    parent=parent or "",
                    is_dir=True,
                    size=None,
                    mtime_ns=st.st_mtime_ns,
                    ctime_ns=st.st_ctime_ns,
                ),
                root=source_key,
            )
            if old_entry is None or not old_entry.is_dir:
                changed = True

        scan = (
            old is None
            or old.mtime_ns != st.st_mtime_ns
            or old.ctime_ns != st.st_ctime_ns
            or old.inode != st.st_ino
            or old.device != st.st_dev
        )
        if scan:
            scan_changed, child_dirs, _new_dirs = _scan_directory(
                catalog,
                config,
                source_key,
                source,
                logger,
                current,
                actual,
                st,
                watcher,
                scanned,
            )
            changed |= scan_changed
        else:
            child_dirs = catalog.get_child_dirs(current, root=source_key)

        for child in reversed(child_dirs):
            pending.append(child)
    return changed


def _scan_directory(
    catalog: Catalog,
    config: Config,
    source_key: str,
    source: Source,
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
        if rel_path and exc.errno in (errno.ENOENT, errno.ENOTDIR):
            if watcher is not None:
                watcher.remove_tree(rel_path)
            catalog.delete_subtree(rel_path, root=source_key)
            return True, [], []
        current_dir_state = catalog.get_dir(rel_path, root=source_key)
        if current_dir_state is not None:
            catalog.upsert_dir(
                rel_path,
                current_dir_state.parent,
                0,
                0,
                inode=current_dir_state.inode,
                device=current_dir_state.device,
                root=source_key,
            )
        return False, [], []

    if scanned is not None:
        scanned.append(rel_path)

    current: dict[str, tuple[bool, os.stat_result]] = {}
    failed: set[str] = set()
    normalized_exclude_paths = config.effective_exclude_paths(source)
    excludes = config.effective_excludes(source)
    for entry in raw_entries:
        reason = invalid_path_reason(entry.name)
        if reason:
            logger.warning("skipping %s: %s", entry.path, reason)
            continue
        if _excluded(entry.name, excludes):
            continue
        rel = f"{rel_path}/{entry.name}" if rel_path else entry.name
        if is_path_excluded(rel, normalized_exclude_paths):
            continue
        try:
            if entry.is_symlink():
                continue
            child_stat = entry.stat(follow_symlinks=False)
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError as exc:
            logger.warning("cannot stat %s: %s", entry.path, exc)
            failed.add(rel)
            continue
        current[rel] = (is_dir, child_stat)

    old_children = catalog.get_entries_by_parent(rel_path, root=source_key)
    changed = False

    for old_path in sorted(old_children):
        if old_path in current or old_path in failed:
            continue
        old_entry = old_children[old_path]
        if old_entry.is_dir:
            if watcher is not None:
                watcher.remove_tree(old_path)
            catalog.delete_subtree(old_path, root=source_key)
        else:
            catalog.delete_entry(old_path, root=source_key)
        changed = True

    child_dirs: list[str] = []
    new_dirs: list[str] = []
    for rel in sorted(current):
        is_dir, child_stat = current[rel]
        old_entry = old_children.get(rel)
        if old_entry is not None and old_entry.is_dir and not is_dir:
            if watcher is not None:
                watcher.remove_tree(rel)
            catalog.delete_subtree(rel, root=source_key)
            old_entry = None
        elif old_entry is not None and not old_entry.is_dir and is_dir:
            old_entry = None

        old_dir_state = catalog.get_dir(rel, root=source_key) if is_dir else None
        replaced_dir = (
            is_dir
            and old_dir_state is not None
            and bool(old_dir_state.inode or old_dir_state.device)
            and (
                old_dir_state.inode != child_stat.st_ino
                or old_dir_state.device != child_stat.st_dev
            )
        )
        if replaced_dir:
            if watcher is not None:
                watcher.remove_tree(rel)
            catalog.delete_subtree(rel, root=source_key)
            old_entry = None
            old_dir_state = None

        entry = CatalogEntry(
            path=rel,
            parent=rel_path,
            is_dir=is_dir,
            size=None if is_dir else child_stat.st_size,
            mtime_ns=child_stat.st_mtime_ns,
            ctime_ns=child_stat.st_ctime_ns,
        )
        catalog.upsert_entry(entry, root=source_key)
        if old_entry is None or old_entry.is_dir != is_dir:
            changed = True

        if is_dir:
            child_dirs.append(rel)
            dir_state = catalog.get_dir(rel, root=source_key)
            is_new = old_entry is None or dir_state is None or dir_state.mtime_ns == 0
            if watcher is not None:
                if is_new:
                    watcher.remove_watch(rel)
                watcher.add_watch(rel)
            if is_new:
                catalog.upsert_dir(
                    rel,
                    rel_path,
                    0,
                    0,
                    inode=child_stat.st_ino,
                    device=child_stat.st_dev,
                    root=source_key,
                )
                new_dirs.append(rel)

    parent = _parent_path(rel_path) if rel_path else None
    catalog.upsert_dir(
        rel_path,
        parent,
        dir_stat.st_mtime_ns,
        dir_stat.st_ctime_ns,
        inode=dir_stat.st_ino,
        device=dir_stat.st_dev,
        root=source_key,
    )

    return changed, child_dirs, new_dirs


def refresh_dir(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    rel_path: str,
    watcher: InotifyWatcher | None = None,
    scanned: list[str] | None = None,
    *,
    source: Source | None = None,
    source_key: str | None = None,
) -> bool:
    """Refresh one directory after a namespace event."""
    key, resolved_source = _resolve_source(config, source, source_key)
    with catalog.transaction():
        changed = _refresh_dir(
            catalog,
            config,
            key,
            resolved_source,
            logger,
            rel_path,
            watcher,
            scanned,
        )
        if changed:
            catalog.set_meta("pending_publish", "1")
        return changed


def _refresh_dir(
    catalog: Catalog,
    config: Config,
    source_key: str,
    source: Source,
    logger: logging.Logger,
    rel_path: str,
    watcher: InotifyWatcher | None,
    scanned: list[str] | None = None,
) -> bool:
    try:
        actual = _actual_path(source, rel_path)
    except ValueError as exc:
        logger.warning("removing unsafe catalog path %r: %s", rel_path, exc)
        catalog.delete_subtree(rel_path, root=source_key)
        return True
    try:
        st = os.stat(actual, follow_symlinks=(rel_path == ""))
    except OSError as exc:
        logger.warning("cannot stat %s: %s", actual, exc)
        if rel_path and exc.errno in (errno.ENOENT, errno.ENOTDIR):
            if watcher is not None:
                watcher.remove_tree(rel_path)
            catalog.delete_subtree(rel_path, root=source_key)
            return True
        old_state = catalog.get_dir(rel_path, root=source_key)
        if old_state is not None:
            catalog.upsert_dir(
                rel_path,
                old_state.parent,
                0,
                0,
                inode=old_state.inode,
                device=old_state.device,
                root=source_key,
            )
        return False

    if not stat.S_ISDIR(st.st_mode):
        if rel_path:
            if watcher is not None:
                watcher.remove_tree(rel_path)
            catalog.delete_subtree(rel_path, root=source_key)
            return True
        return False

    old = catalog.get_dir(rel_path, root=source_key)
    if watcher is not None:
        if old is not None and (old.inode != st.st_ino or old.device != st.st_dev):
            watcher.remove_tree(rel_path)
            watcher.remove_watch(rel_path)
        watcher.add_watch(rel_path)

    changed = False
    if rel_path:
        old_entry = catalog.get_entry(rel_path, root=source_key)
        catalog.upsert_entry(
            CatalogEntry(
                path=rel_path,
                parent=_parent_path(rel_path),
                is_dir=True,
                size=None,
                mtime_ns=st.st_mtime_ns,
                ctime_ns=st.st_ctime_ns,
            ),
            root=source_key,
        )
        if old_entry is None or not old_entry.is_dir:
            changed = True

    scan_changed, _child_dirs, new_dirs = _scan_directory(
        catalog,
        config,
        source_key,
        source,
        logger,
        rel_path,
        actual,
        st,
        watcher,
        scanned,
    )
    changed |= scan_changed
    for child in new_dirs:
        changed |= _reconcile_dir(
            catalog,
            config,
            source_key,
            source,
            logger,
            child,
            watcher,
            scanned,
        )
    return changed


def process_inotify_events(
    catalog: Catalog,
    config: Config,
    logger: logging.Logger,
    watcher: InotifyWatcher,
    events: list[InotifyEvent],
    scanned: list[str] | None = None,
    *,
    source: Source | None = None,
    source_key: str | None = None,
) -> tuple[bool, bool]:
    """Apply inotify events to the catalog.

    Returns (changed, need_full_reconcile).
    """
    key, resolved_source = _resolve_source(config, source, source_key)
    return _process_source_events(
        catalog,
        config,
        key,
        resolved_source,
        logger,
        watcher,
        events,
        scanned,
    )


def _process_source_events(
    catalog: Catalog,
    config: Config,
    source_key: str,
    source: Source,
    logger: logging.Logger,
    watcher: InotifyWatcher,
    events: list[InotifyEvent],
    scanned: list[str] | None = None,
) -> tuple[bool, bool]:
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
        if event.mask & (IN_DELETE_SELF | IN_MOVE_SELF):
            parent = _parent_path(event.rel_path)
            dirty_parents.add(parent)
            watcher.remove_watch(event.rel_path)
        if event.name:
            rel = f"{event.rel_path}/{event.name}" if event.rel_path else event.name
            if _excluded(event.name, config.effective_excludes(source)):
                continue
            if is_path_excluded(rel, config.effective_exclude_paths(source)):
                continue
            dirty_parents.add(event.rel_path)

    changed = False
    if need_reconcile:
        with catalog.transaction():
            changed = _reconcile_dir(
                catalog,
                config,
                source_key,
                source,
                logger,
                "",
                watcher,
                scanned,
            )
            if changed:
                catalog.set_meta("pending_publish", "1")
    else:
        for parent in sorted(dirty_parents):
            changed |= refresh_dir(
                catalog,
                config,
                logger,
                parent,
                watcher,
                scanned,
                source=source,
                source_key=source_key,
            )
    return changed, need_reconcile


def _output_file_invalid(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return not stat.S_ISREG(st.st_mode) or st.st_size <= 0


def _outputs_missing(config: Config) -> bool:
    if _output_file_invalid(config.output_dir / config.plocate_name):
        return True
    if config.efu_enabled and _output_file_invalid(config.output_dir / config.efu_name):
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
        cleanup_stale_temp_dirs(output_dir, log)
        catalog = Catalog(output_dir / config.catalog_name)
        try:
            scanned: list[str] = []
            initialized, changed = ensure_catalog(catalog, config, log, scanned=scanned)
            published = False
            plocate_db: Path | None = None
            efu_file: Path | None = None
            if initialized or changed or _outputs_missing(config):
                result = publish_and_mark(catalog, config, log)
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


def _allocate_watch_budgets(counts: Mapping[str, int], limit: int) -> dict[str, int]:
    """Distribute a global inotify watch budget across sources."""
    budgets = {key: 0 for key in counts}
    active = {key: count for key, count in sorted(counts.items()) if count > 0}
    if limit <= 0 or not active:
        return budgets
    total = sum(active.values())
    if total <= limit:
        budgets.update(active)
        return budgets
    keys = sorted(active)
    if limit < len(keys):
        for key in sorted(keys, key=lambda key: (-active[key], key))[:limit]:
            budgets[key] = 1
        return budgets
    for key in keys:
        budgets[key] = 1
    remaining = limit - len(keys)
    needs = {key: active[key] - 1 for key in keys}
    total_need = sum(needs.values())
    if total_need > 0 and remaining > 0:
        shares = {key: remaining * needs[key] / total_need for key in keys}
        floors = {key: int(shares[key]) for key in keys}
        used = 0
        for key in keys:
            budgets[key] += floors[key]
            used += floors[key]
        leftover = remaining - used
        order = sorted(keys, key=lambda key: (-(shares[key] - floors[key]), key))
        for key in order[:leftover]:
            budgets[key] += 1
    return {key: min(value, counts[key]) for key, value in budgets.items()}


def _start_watchers(catalog: Catalog, config: Config, logger: logging.Logger) -> dict[str, InotifyWatcher]:
    dir_paths: dict[str, list[str]] = {}
    for key, _source in config.iter_sources():
        paths: list[str] = []
        for rel_path in catalog.iter_dir_paths(root=key):
            if not is_safe_relative_path(rel_path):
                logger.warning("skipping unsafe inotify watch path: %r", rel_path)
                continue
            paths.append(rel_path)
        paths.sort(key=lambda path: (path.count("/"), path))
        dir_paths[key] = paths

    total_dirs = sum(len(paths) for paths in dir_paths.values())
    budgets: dict[str, int] | None = None
    limit = inotify_watch_limit()
    if limit is not None and total_dirs > limit:
        budgets = _allocate_watch_budgets(
            {key: len(paths) for key, paths in dir_paths.items()},
            limit,
        )
        logger.warning(
            "inotify max_user_watches=%d is smaller than %d catalog directories; "
            "using partial watches (%d total) and periodic reconciliation for "
            "unwatched directories (raise fs.inotify.max_user_watches for full live updates)",
            limit,
            total_dirs,
            sum(budgets.values()),
        )

    watchers: dict[str, InotifyWatcher] = {}
    current: InotifyWatcher | None = None
    try:
        for key, source in config.iter_sources():
            paths = dir_paths[key]
            budget = None if budgets is None else budgets.get(key, 0)
            if budget == 0 and paths:
                logger.warning(
                    "inotify watch budget is 0 for %s; using periodic directory reconciliation",
                    key,
                )
                continue
            try:
                current = InotifyWatcher(
                    _resolved_root(source.source_dir),
                    logger,
                    max_watches=budget,
                )
            except WatchError as exc:
                current = None
                logger.warning(
                    "inotify unavailable for %s (%s); using periodic directory reconciliation",
                    key,
                    exc,
                )
                continue

            for rel_path in paths:
                current.add_watch(rel_path)
                if current.limit_reached:
                    break
            watched = len(current.rel_to_wd)
            if watched == 0:
                if current.limit_reached or paths:
                    logger.warning(
                        "no inotify watches could be installed for %s; using periodic directory reconciliation",
                        key,
                    )
                current.close()
                current = None
                continue
            if watched < len(paths) or current.limit_reached:
                logger.warning(
                    "using partial inotify watches for %s: %d/%d directories; "
                    "unwatched directories rely on periodic reconciliation",
                    key,
                    watched,
                    len(paths),
                )
            watchers[key] = current
            current = None
        return watchers
    except BaseException:
        if current is not None:
            current.close()
        for watcher in watchers.values():
            watcher.close()
        raise


def _poll_watchers(
    watchers: Mapping[str, InotifyWatcher],
    timeout: float,
) -> dict[str, list[InotifyEvent]]:
    if not watchers:
        return {}
    fds = [w.fd for w in watchers.values() if w.fd >= 0 and not w.broken]
    if not fds:
        return {}
    try:
        ready, _, _ = select.select(fds, [], [], max(0.0, timeout))
    except (OSError, ValueError):
        ready = fds
    ready_fds = set(ready)
    events: dict[str, list[InotifyEvent]] = {}
    for key, watcher in watchers.items():
        if watcher.fd not in ready_fds:
            continue
        polled = watcher.poll(0.0)
        if polled:
            events[key] = polled
    return events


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
        cleanup_stale_temp_dirs(output_dir, log)
        catalog = Catalog(output_dir / config.catalog_name)
        watchers: dict[str, InotifyWatcher] = {}
        try:
            initialized, changed = ensure_catalog(catalog, config, log, reconcile=False)
            dirty = initialized or changed or _outputs_missing(config)
            if dirty:
                try:
                    result = publish_and_mark(catalog, config, log)
                except Exception:
                    log.exception("initial publishing failed; will retry")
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

            try:
                watchers = _start_watchers(catalog, config, log)
            except Exception:
                log.exception("starting watchers failed; using periodic reconciliation")
                watchers = {}

            startup_reconcile_failed = False
            try:
                if reconcile_tree(catalog, config, log, watchers):
                    dirty = True
            except Exception:
                log.exception("initial watcher reconciliation failed")
                startup_reconcile_failed = True
            for key in [key for key, watcher in watchers.items() if watcher.broken]:
                log.warning(
                    "inotify watcher became unavailable for %s; using periodic reconciliation",
                    key,
                )
                watchers[key].close()
                del watchers[key]

            source_pairs = config.iter_sources()
            if not watchers:
                watcher_label = "reconcile-only"
            elif len(watchers) == len(source_pairs):
                watcher_label = "inotify"
            else:
                watcher_label = f"inotify({len(watchers)}/{len(source_pairs)})"
            log.info(
                "incremental daemon started: watcher=%s interval=%.0fs publish_delay=%.1fs entries=%d",
                watcher_label,
                config.interval_seconds,
                config.publish_delay_seconds,
                catalog.counts()[0],
            )

            sources_by_key = dict(source_pairs)
            now = time.monotonic()
            next_reconcile = now + (
                min(config.interval_seconds, RECONCILE_RETRY_SECONDS)
                if startup_reconcile_failed
                else config.interval_seconds
            )
            max_publish_delay = max(
                config.publish_delay_seconds,
                min(config.interval_seconds, max(30.0, config.publish_delay_seconds * 6.0)),
            )
            dirty_since: float | None = now if dirty else None
            publish_at: float | None = (now + config.publish_delay_seconds) if dirty else None

            def mark_dirty(at: float) -> None:
                nonlocal dirty, dirty_since, publish_at
                if not dirty or dirty_since is None:
                    dirty = True
                    dirty_since = at
                deadline = at + config.publish_delay_seconds
                if dirty_since is not None:
                    deadline = min(deadline, dirty_since + max_publish_delay)
                publish_at = deadline

            while not stop.is_set():
                now = time.monotonic()
                if watchers:
                    timeout = max(0.0, min(1.0, next_reconcile - now))
                    if dirty and publish_at is not None:
                        timeout = max(0.0, min(timeout, publish_at - now))
                    try:
                        events_by_key = _poll_watchers(watchers, timeout)
                    except Exception:
                        log.exception("polling watchers failed")
                        events_by_key = {}
                        stop.wait(0.1)
                    for key, events in events_by_key.items():
                        watcher = watchers.get(key)
                        if watcher is None:
                            continue
                        try:
                            changed, _ = _process_source_events(
                                catalog,
                                config,
                                key,
                                sources_by_key[key],
                                log,
                                watcher,
                                events,
                            )
                        except Exception:
                            log.exception("processing inotify events failed for %s", key)
                            changed = False
                        if changed:
                            mark_dirty(time.monotonic())
                    for key in [key for key, watcher in watchers.items() if watcher.broken]:
                        log.warning(
                            "inotify watcher stopped working for %s; using periodic reconciliation",
                            key,
                        )
                        watchers[key].close()
                        del watchers[key]
                    if not watchers and dirty and publish_at is None:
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
                        changed = reconcile_tree(catalog, config, log, watchers)
                    except Exception:
                        log.exception("periodic reconciliation failed; will retry")
                        changed = False
                        next_reconcile = time.monotonic() + min(
                            config.interval_seconds, RECONCILE_RETRY_SECONDS
                        )
                    else:
                        next_reconcile = time.monotonic() + config.interval_seconds
                    if changed:
                        mark_dirty(time.monotonic())
                    for key in [key for key, watcher in watchers.items() if watcher.broken]:
                        log.warning(
                            "inotify watcher stopped working for %s; using periodic reconciliation",
                            key,
                        )
                        watchers[key].close()
                        del watchers[key]

                if dirty and publish_at is not None and time.monotonic() >= publish_at:
                    try:
                        result = publish_and_mark(catalog, config, log)
                    except Exception:
                        log.exception("publishing indexes failed; will retry")
                        retry_at = time.monotonic()
                        dirty_since = retry_at
                        publish_at = retry_at + config.publish_delay_seconds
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
                        dirty_since = None
                        publish_at = None

            if dirty:
                try:
                    result = publish_and_mark(catalog, config, log)
                    log.info(
                        "published indexes on shutdown: entries=%d db=%s",
                        result.entries,
                        result.plocate_db,
                    )
                except Exception:
                    log.exception("final publish failed")
        finally:
            for watcher in watchers.values():
                watcher.close()
            catalog.close()
