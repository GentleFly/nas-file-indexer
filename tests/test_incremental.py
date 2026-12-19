from __future__ import annotations

import csv
import logging
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

import pytest

from nas_file_indexer.config import Config, Source
from nas_file_indexer.incremental import (
    IncrementalStats,
    run_incremental_daemon,
    run_incremental_once,
)
from nas_file_indexer.watcher import IN_CREATE, IN_ISDIR, InotifyWatcher

HAS_PLOCATE = shutil.which("plocate-build") is not None and shutil.which("plocate") is not None
pytestmark = pytest.mark.skipif(not HAS_PLOCATE, reason="plocate-build/plocate are not installed")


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
        plocate_prefix=source_overrides.pop("plocate_prefix", "/mnt/nas/users"),
        efu_prefix=source_overrides.pop("efu_prefix", r"\\server\users"),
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


def create_tree(source: Path) -> None:
    (source / "alice" / "docs").mkdir(parents=True)
    (source / "bob").mkdir(parents=True)
    (source / "alice" / "docs" / "report.pdf").write_text("pdf", encoding="utf-8")
    (source / "bob" / "Пример фильма.mp4").write_text("video", encoding="utf-8")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("ignored", encoding="utf-8")


def efu_rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(stream))


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@contextmanager
def running_daemon(config: Config) -> Iterator[list[BaseException]]:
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
        yield errors
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []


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
    assert stats.scanned_directories == ()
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
    assert "/mnt/nas/users/bob/Пример фильма.mp4" in result.stdout.splitlines()

    rows = efu_rows(stats.efu_file)
    assert rows[0] == ["Filename"]
    filenames = {row[0] for row in rows[1:]}
    assert r"\\server\users\alice\docs\report.pdf" in filenames
    assert r"\\server\users\bob\Пример фильма.mp4" in filenames
    assert all(len(row) == 1 for row in rows)


def test_incremental_reconcile_scans_only_changed_directories(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    first = run_incremental_once(config)
    assert first.initialized is True

    (source / "alice" / "docs" / "new.txt").write_text("new", encoding="utf-8")
    second = run_incremental_once(config)

    assert second.initialized is False
    assert second.changed is True
    assert second.published is True
    assert second.scanned_directories == ("alice/docs",)
    rows = efu_rows(output / config.efu_name)
    assert r"\\server\users\alice\docs\new.txt" in {row[0] for row in rows[1:]}

    third = run_incremental_once(config)
    assert third.initialized is False
    assert third.changed is False
    assert third.published is False
    assert third.scanned_directories == ()


def test_incremental_handles_delete_and_directory_rename(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    run_incremental_once(config)

    (source / "alice" / "docs" / "report.pdf").rename(source / "alice" / "docs" / "renamed.pdf")
    (source / "alice" / "docs").rename(source / "alice" / "renamed-docs")
    stats = run_incremental_once(config)

    assert stats.changed is True
    rows = efu_rows(output / config.efu_name)
    names = {row[0] for row in rows[1:]}
    assert r"\\server\users\alice\renamed-docs\renamed.pdf" in names
    assert r"\\server\users\alice\docs\report.pdf" not in names
    assert r"\\server\users\alice\docs" + "\\" not in names


def test_incremental_output_equal_source_root_does_not_republish_loop(tmp_path: Path) -> None:
    source = tmp_path / "users"
    create_tree(source)
    config = make_config(
        tmp_path,
        source,
        source,
        efu_prefix="",
        efu_relative=True,
    )

    first = run_incremental_once(config)
    assert first.initialized is True
    assert first.published is True
    assert first.files == 2
    assert (source / "plocate.db").exists()
    assert (source / "files.efu").exists()
    assert (source / "catalog.sqlite3").exists()
    rows = efu_rows(source / "files.efu")
    assert rows[0] == ["Filename"]
    names = {row[0] for row in rows[1:]}
    assert r"alice\docs\report.pdf" in names
    assert r"bob\Пример фильма.mp4" in names
    assert not any(name.endswith(".efu") or name.endswith(".db") for name in names)

    second = run_incremental_once(config)
    assert second.initialized is False
    assert second.changed is False
    assert second.published is False
    assert second.scanned_directories == ("",)

    (source / "alice" / "docs" / "new.txt").write_text("new", encoding="utf-8")
    third = run_incremental_once(config)
    assert third.changed is True
    assert third.published is True
    rows = efu_rows(source / "files.efu")
    names = {row[0] for row in rows[1:]}
    assert r"alice\docs\new.txt" in names
    assert not any("plocate.db" in name or "catalog.sqlite3" in name for name in names)


def test_incremental_exclude_paths_and_output_inside_source(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = source / "index"
    create_tree(source)
    (source / "alice" / "cache").mkdir()
    (source / "alice" / "cache" / "hidden.txt").write_text("hidden", encoding="utf-8")
    config = make_config(
        tmp_path,
        source,
        output,
        exclude_paths=("index", "alice/cache"),
    )

    first = run_incremental_once(config)
    assert first.initialized is True
    assert first.files == 2
    rows = efu_rows(output / config.efu_name)
    names = {row[0] for row in rows[1:]}
    assert not any("cache" in name for name in names)
    assert not any("index" in name for name in names)

    second = run_incremental_once(config)
    assert second.initialized is False
    assert second.changed is False
    assert second.published is False

    changed_config = make_config(tmp_path, source, output, exclude_paths=("index",))
    third = run_incremental_once(changed_config)
    assert third.initialized is True
    rows = efu_rows(output / changed_config.efu_name)
    names = {row[0] for row in rows[1:]}
    assert r"\\server\users\alice\cache\hidden.txt" in names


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
    assert r"\\server\users\alice\docs\report.pdf" not in names
    assert r"\\server\users\bob\Пример фильма.mp4" in names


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


def test_incremental_relative_efu_in_subdirectory_uses_parent_prefix(tmp_path: Path) -> None:
    source = tmp_path / "users"
    output = source / ".nas-index"
    create_tree(source)
    config = make_config(
        tmp_path,
        source,
        output,
        exclude_paths=(".nas-index",),
        efu_prefix="",
        efu_relative=True,
        efu_relative_prefix="..",
    )

    first = run_incremental_once(config)
    assert first.initialized is True
    assert first.published is True
    rows = efu_rows(output / config.efu_name)
    assert rows[0] == ["Filename"]
    names = {row[0] for row in rows[1:]}
    assert r"..\alice\docs\report.pdf" in names
    assert r"..\bob\Пример фильма.mp4" in names
    assert not any(".nas-index" in name for name in names)

    second = run_incremental_once(config)
    assert second.initialized is False
    assert second.changed is False
    assert second.published is False


def test_incremental_daemon_publishes_live_change(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    with running_daemon(config):
        assert wait_until(lambda: (output / config.efu_name).exists())
        (source / "alice" / "docs" / "live.txt").write_text("live", encoding="utf-8")
        found = wait_until(
            lambda: r"\\server\users\alice\docs\live.txt"
            in {row[0] for row in efu_rows(output / config.efu_name)[1:]}
        )
        assert found, "live change was not published by daemon"


def test_incremental_daemon_publishes_new_nested_directory(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    with running_daemon(config):
        assert wait_until(lambda: (output / config.efu_name).exists())
        new_dir = source / "alice" / "newdir"
        new_dir.mkdir()
        (new_dir / "deep.txt").write_text("deep", encoding="utf-8")
        found = wait_until(
            lambda: r"\\server\users\alice\newdir\deep.txt"
            in {row[0] for row in efu_rows(output / config.efu_name)[1:]}
        )
        assert found, "new nested directory was not published by daemon"


def test_incremental_daemon_reconciles_changes_made_while_stopped(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output)
    run_incremental_once(config)

    (source / "alice" / "docs" / "report.pdf").unlink()
    (source / "alice" / "docs" / "while-stopped.txt").write_text("x", encoding="utf-8")
    with running_daemon(config):
        def published() -> bool:
            names = {row[0] for row in efu_rows(output / config.efu_name)[1:]}
            return (
                r"\\server\users\alice\docs\while-stopped.txt" in names
                and r"\\server\users\alice\docs\report.pdf" not in names
            )

        assert wait_until(published), "changes made while daemon was stopped were not reconciled"


def test_incremental_supports_relative_efu(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    config = make_config(tmp_path, source, output, efu_prefix="", efu_relative=True)

    stats = run_incremental_once(config)

    assert stats.efu_file is not None
    rows = efu_rows(stats.efu_file)
    assert rows[0] == ["Filename"]
    filenames = {row[0] for row in rows[1:]}
    assert r"alice\docs\report.pdf" in filenames
    assert r"bob\Пример фильма.mp4" in filenames
    assert all(not name.startswith("\\") for name in filenames)


def test_cli_incremental_once_with_relative_efu(tmp_path: Path) -> None:
    from nas_file_indexer.__main__ import main

    source = tmp_path / "source"
    output = tmp_path / "output"
    create_tree(source)
    (source / "alice" / "cache").mkdir()
    (source / "alice" / "cache" / "hidden.txt").write_text("hidden", encoding="utf-8")
    config_path = tmp_path / "indexer.toml"
    config_path.write_text(
        f"""
output_dir = "{output}"
incremental = true

[[sources]]
name = "users"
source = "{source}"
plocate_prefix = "/mnt/nas/users"
efu_relative = true
exclude_paths = ["alice/cache"]
""",
        encoding="utf-8",
    )
    code = main(["--config", str(config_path), "--once"])
    assert code == 0
    assert (output / "plocate.db").exists()
    assert (output / "files.efu").exists()
    assert (output / "catalog.sqlite3").exists()
    rows = efu_rows(output / "files.efu")
    assert rows[0] == ["Filename"]
    names = {row[0] for row in rows[1:]}
    assert r"alice\docs\report.pdf" in names
    assert r"alice\cache\hidden.txt" not in names
