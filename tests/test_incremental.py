from __future__ import annotations

import csv
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from nas_file_indexer import incremental
from nas_file_indexer.catalog import Catalog
from nas_file_indexer.config import Config
from nas_file_indexer.incremental import (
    IncrementalStats,
    process_inotify_events,
    refresh_dir,
    run_incremental_daemon,
    run_incremental_once,
)
from nas_file_indexer.watcher import (
    IN_CREATE,
    IN_ISDIR,
    IN_Q_OVERFLOW,
    InotifyEvent,
    InotifyWatcher,
)

HAS_PLOCATE = shutil.which("plocate-build") is not None and shutil.which("plocate") is not None
pytestmark = pytest.mark.skipif(not HAS_PLOCATE, reason="plocate-build/plocate are not installed")


def make_config(tmp_path: Path, source: Path, output: Path, **overrides) -> Config:
    values = dict(
        source_dir=source,
        output_dir=output,
        plocate_prefix="/mnt/nas/users",
        efu_enabled=True,
        efu_prefix=r"\\truenas\users",
        incremental=True,
        interval_seconds=3600,
        publish_delay_seconds=0.05,
    )
    values.update(overrides)
    return Config(**values)


def create_tree(source: Path) -> None:
    (source / "alexey" / "docs").mkdir(parents=True)
    (source / "anastasia").mkdir(parents=True)
    (source / "alexey" / "docs" / "report.pdf").write_text("pdf", encoding="utf-8")
    (source / "anastasia" / "Мой фильм.mp4").write_text("video", encoding="utf-8")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("ignored", encoding="utf-8")


def efu_rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(stream))


def test_incremental_first_run_builds_catalog_and_filename_only_efu(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)

    stats = run_incremental_once(config)

    assert isinstance(stats, IncrementalStats)
    assert stats.initialized is True
    assert stats.changed is True
    assert stats.published is True
    assert stats.files == 2
    assert stats.directories == 3
    assert stats.plocate_db is not None and stats.plocate_db.exists()
    assert stats.efu_file is not None and stats.efu_file.exists()
    assert (output / config.catalog_name).exists()

    result = subprocess.run(
        ["plocate", "-d", str(stats.plocate_db), "-i", "фильм"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "/mnt/nas/users/anastasia/Мой фильм.mp4" in result.stdout.splitlines()

    rows = efu_rows(stats.efu_file)
    assert rows[0] == ["Filename"]
    filenames = {row[0] for row in rows[1:]}
    assert r"\\truenas\users\alexey\docs\report.pdf" in filenames
    assert r"\\truenas\users\anastasia\Мой фильм.mp4" in filenames
    assert all(len(row) == 1 for row in rows)


def test_incremental_reconcile_scans_only_changed_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    first = run_incremental_once(config)
    assert first.initialized is True

    scanned: list[str] = []
    original_scan = incremental._scan_directory

    def tracking_scan(catalog, cfg, logger, rel_path, actual, dir_stat, watcher):
        scanned.append(rel_path)
        return original_scan(catalog, cfg, logger, rel_path, actual, dir_stat, watcher)

    monkeypatch.setattr(incremental, "_scan_directory", tracking_scan)
    monkeypatch.setattr(
        incremental,
        "scan_tree",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("full scan used")),
    )

    new_file = source / "alexey" / "docs" / "new.txt"
    new_file.write_text("new", encoding="utf-8")
    second = run_incremental_once(config)

    assert second.initialized is False
    assert second.changed is True
    assert second.published is True
    assert "alexey/docs" in scanned
    assert "" not in scanned
    assert "alexey" not in scanned

    rows = efu_rows(output / config.efu_name)
    assert r"\\truenas\users\alexey\docs\new.txt" in {row[0] for row in rows[1:]}

    scanned.clear()
    third = run_incremental_once(config)
    assert third.initialized is False
    assert third.changed is False
    assert third.published is False
    assert scanned == []


def test_incremental_handles_delete_and_directory_rename(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    run_incremental_once(config)

    (source / "alexey" / "docs" / "report.pdf").rename(source / "alexey" / "docs" / "renamed.pdf")
    (source / "alexey" / "docs").rename(source / "alexey" / "renamed-docs")
    stats = run_incremental_once(config)

    assert stats.changed is True
    rows = efu_rows(output / config.efu_name)
    names = {row[0] for row in rows[1:]}
    assert r"\\truenas\users\alexey\renamed-docs\renamed.pdf" in names
    assert r"\\truenas\users\alexey\docs\report.pdf" not in names
    assert r"\\truenas\users\alexey\docs" + "\\" not in names


def test_incremental_rebuilds_catalog_when_excludes_change(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    run_incremental_once(config)

    changed_config = make_config(tmp_path, source, output, excludes=(".git", "*.pdf"))
    stats = run_incremental_once(changed_config)

    assert stats.initialized is True
    rows = efu_rows(output / changed_config.efu_name)
    names = {row[0] for row in rows[1:]}
    assert r"\\truenas\users\alexey\docs\report.pdf" not in names
    assert r"\\truenas\users\anastasia\Мой фильм.mp4" in names


def test_inotify_watcher_reports_namespace_events(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    logger = logging.getLogger("test")
    watcher = InotifyWatcher(source.resolve(), logger)
    try:
        assert watcher.add_watch("") is not None
        (source / "new.txt").write_text("x", encoding="utf-8")
        (source / "new-dir").mkdir()
        events = watcher.poll(2.0)
    finally:
        watcher.close()

    masks_and_names = [(event.mask, event.name) for event in events]
    assert any(mask & IN_CREATE and name == "new.txt" for mask, name in masks_and_names)
    assert any(mask & IN_CREATE and mask & IN_ISDIR and name == "new-dir" for mask, name in masks_and_names)


def test_process_events_adds_new_directory_recursively(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    run_incremental_once(config)

    catalog = Catalog(output / config.catalog_name)
    logger = logging.getLogger("test")
    watcher = InotifyWatcher(source.resolve(), logger)
    try:
        for rel in catalog.iter_dir_paths():
            watcher.add_watch(rel)
        new_dir = source / "alexey" / "newdir"
        new_dir.mkdir()
        (new_dir / "deep.txt").write_text("deep", encoding="utf-8")
        events = watcher.poll(2.0)
        changed, need_reconcile = process_inotify_events(catalog, config, logger, watcher, events)
        assert need_reconcile is False
        assert changed is True
        assert catalog.get_entry("alexey/newdir/deep.txt") is not None
        assert catalog.get_dir("alexey/newdir") is not None
        assert watcher.rel_to_wd.get("alexey/newdir") is not None
    finally:
        watcher.close()
        catalog.close()


def test_process_overflow_triggers_reconcile(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    run_incremental_once(config)

    catalog = Catalog(output / config.catalog_name)
    logger = logging.getLogger("test")
    watcher = InotifyWatcher(source.resolve(), logger)
    try:
        for rel in catalog.iter_dir_paths():
            watcher.add_watch(rel)
        (source / "alexey" / "docs" / "after-overflow.txt").write_text("x", encoding="utf-8")
        events = [InotifyEvent(-1, IN_Q_OVERFLOW, 0, "", None)]
        changed, need_reconcile = process_inotify_events(catalog, config, logger, watcher, events)
        assert need_reconcile is True
        assert changed is True
        assert catalog.get_entry("alexey/docs/after-overflow.txt") is not None
    finally:
        watcher.close()
        catalog.close()


def test_incremental_daemon_publishes_live_change(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output, interval_seconds=3600, publish_delay_seconds=0.05)
    stop = threading.Event()
    errors: list[BaseException] = []

    def runner() -> None:
        try:
            run_incremental_daemon(config, logging.getLogger("test"), stop)
        except BaseException as exc:  # pragma: no cover - failure diagnostics
            errors.append(exc)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            efu_path = output / config.efu_name
            if efu_path.exists():
                break
            time.sleep(0.05)
        else:
            pytest.fail("initial index was not published")

        (source / "alexey" / "docs" / "live.txt").write_text("live", encoding="utf-8")
        deadline = time.monotonic() + 5
        found = False
        while time.monotonic() < deadline:
            if (output / config.efu_name).exists():
                names = {row[0] for row in efu_rows(output / config.efu_name)[1:]}
                if r"\\truenas\users\alexey\docs\live.txt" in names:
                    found = True
                    break
            time.sleep(0.05)
        assert found, "live change was not published by daemon"
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []


def test_cli_incremental_once(tmp_path: Path) -> None:
    from nas_file_indexer.__main__ import main

    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    code = main(
        [
            "--source",
            str(source),
            "--output",
            str(output),
            "--plocate-prefix",
            "/mnt/nas/users",
            "--efu-prefix",
            r"\\truenas\users",
            "--incremental",
            "--once",
        ]
    )
    assert code == 0
    assert (output / "plocate.db").exists()
    assert (output / "files.efu").exists()
    assert (output / "catalog.sqlite3").exists()
    assert efu_rows(output / "files.efu")[0] == ["Filename"]
