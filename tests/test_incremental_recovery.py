from __future__ import annotations

import errno
import logging
import os
import shutil
from pathlib import Path

import pytest

from nas_file_indexer import scanner
from nas_file_indexer import watcher as watcher_module
from nas_file_indexer.catalog import Catalog
from nas_file_indexer.config import Config, ConfigError, Source
from nas_file_indexer.incremental import (
    _allocate_watch_budgets,
    _resolve_source,
    _start_watchers,
    full_scan_catalog,
    process_inotify_events,
    reconcile_tree,
    run_incremental_once,
)
from nas_file_indexer.watcher import IN_CREATE, InotifyEvent, InotifyWatcher

HAS_PLOCATE = shutil.which("plocate-build") is not None and shutil.which("plocate") is not None
requires_plocate = pytest.mark.skipif(
    not HAS_PLOCATE,
    reason="plocate-build/plocate are not installed",
)


def make_config(tmp_path: Path, source: Path, output: Path, **overrides) -> Config:
    source_overrides = {}
    for key in (
        "plocate_prefix",
        "efu_prefix",
        "efu_relative",
        "efu_relative_prefix",
        "excludes",
        "exclude_paths",
    ):
        if key in overrides:
            source_overrides[key] = overrides.pop(key)
    source_obj = Source(
        source_dir=source,
        plocate_prefix=source_overrides.pop("plocate_prefix", "/mnt/nas/data"),
        efu_prefix=source_overrides.pop("efu_prefix", r"\\server\share"),
        name="default",
        **source_overrides,
    )
    values = dict(
        output_dir=output,
        sources=(source_obj,),
        efu_enabled=True,
        incremental=True,
        interval_seconds=3600,
        publish_delay_seconds=0.05,
    )
    values.update(overrides)
    return Config(**values)


def efu_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@requires_plocate
def test_incremental_detects_replaced_directory_inode(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    (source / "a" / "b").mkdir(parents=True)
    (source / "a" / "b" / "old.txt").write_text("old", encoding="utf-8")
    config = make_config(tmp_path, source, output)
    run_incremental_once(config, logging.getLogger("test"))

    shutil.move(str(source / "a" / "b"), str(tmp_path / "outside-b"))
    (source / "a" / "b").mkdir()
    (source / "a" / "b" / "new.txt").write_text("new", encoding="utf-8")
    stats = run_incremental_once(config, logging.getLogger("test"))

    assert stats.changed is True
    assert stats.published is True
    text = efu_text(output / config.efu_name)
    assert r"\\server\share\a\b\new.txt" in text
    assert "old.txt" not in text


@requires_plocate
def test_incremental_detects_replaced_source_root_inode(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "old.txt").write_text("old", encoding="utf-8")
    config = make_config(tmp_path, source, output)
    run_incremental_once(config, logging.getLogger("test"))

    shutil.move(str(source), str(tmp_path / "old-source"))
    source.mkdir()
    (source / "new.txt").write_text("new", encoding="utf-8")
    stats = run_incremental_once(config, logging.getLogger("test"))

    assert stats.changed is True
    text = efu_text(output / config.efu_name)
    assert r"\\server\share\new.txt" in text
    assert "old.txt" not in text


@requires_plocate
def test_initial_scan_retries_unreadable_directory(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    (source / "locked").mkdir(parents=True)
    (source / "locked" / "hidden.txt").write_text("hidden", encoding="utf-8")
    config = make_config(tmp_path, source, output)

    real_scandir = scanner.os.scandir

    def fake_scandir(path):
        if not isinstance(path, int) and Path(path).name == "locked":
            raise PermissionError(13, "denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(scanner.os, "scandir", fake_scandir)
    first = run_incremental_once(config, logging.getLogger("test"))
    assert first.initialized is True
    assert "hidden.txt" not in efu_text(output / config.efu_name)

    monkeypatch.setattr(scanner.os, "scandir", real_scandir)
    second = run_incremental_once(config, logging.getLogger("test"))
    assert second.changed is True
    assert second.published is True
    assert "hidden.txt" in efu_text(output / config.efu_name)


@requires_plocate
def test_transient_source_root_loss_preserves_catalog_and_outputs(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "keep.txt").write_text("keep", encoding="utf-8")
    config = make_config(tmp_path, source, output)
    run_incremental_once(config, logging.getLogger("test"))
    before = efu_text(output / config.efu_name)

    moved = tmp_path / "source-moved"
    source.rename(moved)
    catalog = Catalog(output / config.catalog_name)
    try:
        changed = reconcile_tree(catalog, config, logging.getLogger("test"))
        assert changed is False
        assert catalog.counts() == (1, 0, 1)
    finally:
        catalog.close()
    assert efu_text(output / config.efu_name) == before

    moved.rename(source)
    (source / "also.txt").write_text("also", encoding="utf-8")
    restored = run_incremental_once(config, logging.getLogger("test"))
    assert restored.changed is True
    assert restored.published is True
    text = efu_text(output / config.efu_name)
    assert "keep.txt" in text
    assert "also.txt" in text


@requires_plocate
def test_excluded_file_change_does_not_publish(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    config = make_config(tmp_path, source, output, excludes=("*.tmp",))
    run_incremental_once(config, logging.getLogger("test"))
    before = efu_text(output / config.efu_name)

    (source / "ignored.tmp").write_text("tmp", encoding="utf-8")
    stats = run_incremental_once(config, logging.getLogger("test"))

    assert stats.changed is False
    assert stats.published is False
    assert efu_text(output / config.efu_name) == before


def test_process_inotify_events_ignores_excluded_names(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    config = make_config(tmp_path, source, output, excludes=("*.tmp",))
    run_incremental_once(config, logging.getLogger("test"))
    catalog = Catalog(output / config.catalog_name)
    watcher = InotifyWatcher(source.resolve(), logging.getLogger("test"))
    try:
        event = InotifyEvent(1, IN_CREATE, 0, "ignored.tmp", "")
        changed, need_reconcile = process_inotify_events(
            catalog,
            config,
            logging.getLogger("test"),
            watcher,
            [event],
        )
        assert changed is False
        assert need_reconcile is False
    finally:
        watcher.close()
        catalog.close()


def test_inotify_watch_limit_reads_sysctl(tmp_path, monkeypatch) -> None:
    (tmp_path / "max_user_watches").write_text("4242\n", encoding="ascii")
    monkeypatch.setattr(watcher_module, "INOTIFY_PROC_DIR", tmp_path)
    assert watcher_module.inotify_watch_limit() == 4242
    (tmp_path / "max_user_watches").unlink()
    assert watcher_module.inotify_watch_limit() is None


def test_allocate_watch_budgets_distributes_without_exceeding_limit() -> None:
    counts = {"users": 100, "films": 2, "torrents": 3}
    budgets = _allocate_watch_budgets(counts, 10)
    assert sum(budgets.values()) == 10
    assert all(1 <= budgets[key] <= counts[key] for key in counts)
    assert budgets["users"] > budgets["torrents"] >= budgets["films"]
    assert _allocate_watch_budgets(counts, 2) == {"users": 1, "films": 0, "torrents": 1}
    assert _allocate_watch_budgets(counts, 200) == counts
    assert _allocate_watch_budgets(counts, 0) == {"users": 0, "films": 0, "torrents": 0}


def test_inotify_watcher_partial_budget_keeps_events(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "sub").mkdir()
    watcher = InotifyWatcher(source.resolve(), logging.getLogger("test"), max_watches=1)
    try:
        assert watcher.add_watch("") is not None
        assert watcher.add_watch("sub") is None
        assert watcher.limit_reached is True
        assert watcher.broken is False
        (source / "new.txt").write_text("x", encoding="utf-8")
        events = watcher.poll(2.0)
    finally:
        watcher.close()
    assert any(event.name == "new.txt" for event in events)


def test_inotify_watcher_enospc_keeps_existing_watches(tmp_path, monkeypatch, caplog) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "sub").mkdir()
    watcher = InotifyWatcher(source.resolve(), logging.getLogger("test"))
    real_add = watcher_module._inotify_add_watch
    calls = {"count": 0}

    def fake_add(fd: int, actual: Path) -> int:
        calls["count"] += 1
        if calls["count"] == 1:
            return real_add(fd, actual)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(watcher_module, "_inotify_add_watch", fake_add)
    try:
        with caplog.at_level(logging.WARNING):
            assert watcher.add_watch("") is not None
            assert watcher.add_watch("sub") is None
        assert watcher.limit_reached is True
        assert watcher.broken is False
        assert "keeping 1 existing watch" in caplog.text
        (source / "after.txt").write_text("x", encoding="utf-8")
        events = watcher.poll(2.0)
    finally:
        watcher.close()
    assert any(event.name == "after.txt" for event in events)


def test_start_watchers_precheck_creates_partial_watcher(tmp_path, monkeypatch, caplog) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    (source / "a" / "b").mkdir(parents=True)
    output.mkdir()
    config = make_config(tmp_path, source, output)
    catalog = Catalog(output / config.catalog_name)
    try:
        for rel_path, parent in (("", None), ("a", ""), ("a/b", "a")):
            actual = source / rel_path if rel_path else source
            st = os.stat(actual)
            catalog.upsert_dir(
                rel_path,
                parent,
                st.st_mtime_ns,
                st.st_ctime_ns,
                inode=st.st_ino,
                device=st.st_dev,
                root="default",
            )
        monkeypatch.setattr("nas_file_indexer.incremental.inotify_watch_limit", lambda: 2)
        with caplog.at_level(logging.WARNING):
            watchers = _start_watchers(catalog, config, logging.getLogger("test"))
        try:
            assert set(watchers) == {"default"}
            watcher = watchers["default"]
            assert set(watcher.rel_to_wd) == {"", "a"}
            assert watcher.limit_reached is True
            assert "max_user_watches=2 is smaller than 3" in caplog.text
            assert "using partial inotify watches" in caplog.text
        finally:
            for watcher in watchers.values():
                watcher.close()
    finally:
        catalog.close()


def test_reconcile_handles_deep_tree_without_recursion(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    output.mkdir()
    current = source
    depth = 1030
    for _ in range(depth):
        current = current / "d"
        current.mkdir()
    config = make_config(tmp_path, source, output)
    catalog = Catalog(output / config.catalog_name)
    try:
        with catalog.transaction():
            warnings = full_scan_catalog(catalog, config, logging.getLogger("test"))
        assert warnings == 0
        (current / "leaf.txt").write_text("leaf", encoding="utf-8")
        assert reconcile_tree(catalog, config, logging.getLogger("test")) is True
        rel_file = "/".join(["d"] * depth + ["leaf.txt"])
        assert catalog.get_entry(rel_file, root="default") is not None
    finally:
        catalog.close()


def test_resolve_source_rejects_mismatched_or_unknown_key(tmp_path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    first_source = Source(source_dir=first, plocate_prefix="/mnt/nas/first", name="first")
    second_source = Source(source_dir=second, plocate_prefix="/mnt/nas/second", name="second")
    config = Config(
        output_dir=tmp_path / "output",
        sources=(first_source, second_source),
    )
    assert _resolve_source(config, None, "second") == ("second", second_source)
    assert _resolve_source(config, second_source, None) == ("second", second_source)
    with pytest.raises(ConfigError):
        _resolve_source(config, second_source, "first")
    with pytest.raises(ConfigError):
        _resolve_source(config, None, "missing")
