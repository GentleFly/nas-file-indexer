from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from nas_file_indexer import scanner
from nas_file_indexer.catalog import Catalog
from nas_file_indexer.config import Config, ConfigError, Source
from nas_file_indexer.incremental import (
    _resolve_source,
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
    values = dict(
        source_dir=source,
        output_dir=output,
        plocate_prefix="/mnt/nas/data",
        efu_prefix=r"\\server\share",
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


def test_resolve_source_rejects_mismatched_or_unknown_key(tmp_path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    first_source = Source(source_dir=first, plocate_prefix="/mnt/nas/first", name="first")
    second_source = Source(source_dir=second, plocate_prefix="/mnt/nas/second", name="second")
    config = Config(
        source_dir=first,
        output_dir=tmp_path / "output",
        plocate_prefix="/mnt/nas/first",
        sources=(first_source, second_source),
    )
    assert _resolve_source(config, None, "second") == ("second", second_source)
    assert _resolve_source(config, second_source, None) == ("second", second_source)
    with pytest.raises(ConfigError):
        _resolve_source(config, second_source, "first")
    with pytest.raises(ConfigError):
        _resolve_source(config, None, "missing")
