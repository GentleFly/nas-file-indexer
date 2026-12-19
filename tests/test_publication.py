from __future__ import annotations

import csv
import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Callable

import pytest

from nas_file_indexer import incremental, plocate
from nas_file_indexer.config import Config, Source
from nas_file_indexer.incremental import run_incremental_daemon, run_incremental_once
from nas_file_indexer.indexer import run_once
from nas_file_indexer.plocate import PlocateBuildError, build_plocate_db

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


def efu_names(path: Path) -> set[str]:
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    return {row[0] for row in rows[1:]}


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@requires_plocate
def test_incremental_retries_publish_after_failed_publish(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    config = make_config(tmp_path, source, output)
    first = run_incremental_once(config, logging.getLogger("test"))
    assert first.published is True

    (source / "b.txt").write_text("b", encoding="utf-8")
    original = plocate.build_plocate_db

    def fail_build(*args, **kwargs):
        raise PlocateBuildError("transient build failure")

    monkeypatch.setattr(plocate, "build_plocate_db", fail_build)
    with pytest.raises(PlocateBuildError, match="transient"):
        run_incremental_once(config, logging.getLogger("test"))

    monkeypatch.setattr(plocate, "build_plocate_db", original)
    retry = run_incremental_once(config, logging.getLogger("test"))
    assert retry.initialized is False
    assert retry.changed is True
    assert retry.published is True
    names = efu_names(output / config.efu_name)
    assert r"\\server\share\a.txt" in names
    assert r"\\server\share\b.txt" in names

    third = run_incremental_once(config, logging.getLogger("test"))
    assert third.changed is False
    assert third.published is False


@requires_plocate
def test_incremental_retries_after_partial_output_replace_failure(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    config = make_config(tmp_path, source, output)
    run_incremental_once(config, logging.getLogger("test"))
    (source / "b.txt").write_text("b", encoding="utf-8")

    real_replace = os.replace

    def fail_efu_replace(src, dst):
        if Path(dst) == output / config.efu_name:
            raise OSError("simulated EFU replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr("nas_file_indexer.indexer.os.replace", fail_efu_replace)
    with pytest.raises(OSError, match="simulated EFU replace failure"):
        run_incremental_once(config, logging.getLogger("test"))
    monkeypatch.setattr("nas_file_indexer.indexer.os.replace", real_replace)

    retry = run_incremental_once(config, logging.getLogger("test"))
    assert retry.published is True
    names = efu_names(output / config.efu_name)
    assert r"\\server\share\b.txt" in names
    query = __import__("subprocess").run(
        ["plocate", "-d", str(output / config.plocate_name), "-i", "b.txt"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert query.returncode == 0, query.stderr
    assert "/mnt/nas/data/b.txt" in query.stdout.splitlines()


@requires_plocate
def test_efu_toggle_republishes_and_removes_stale_efu(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    enabled = make_config(tmp_path, source, output, efu_enabled=True)
    run_incremental_once(enabled, logging.getLogger("test"))
    assert (output / enabled.efu_name).exists()

    (source / "b.txt").write_text("b", encoding="utf-8")
    disabled = make_config(tmp_path, source, output, efu_enabled=False)
    stats_disabled = run_incremental_once(disabled, logging.getLogger("test"))
    assert stats_disabled.changed is True
    assert stats_disabled.published is True
    assert not (output / disabled.efu_name).exists()

    (source / "c.txt").write_text("c", encoding="utf-8")
    reenabled = make_config(tmp_path, source, output, efu_enabled=True)
    stats_reenabled = run_incremental_once(reenabled, logging.getLogger("test"))
    assert stats_reenabled.changed is True
    assert stats_reenabled.published is True
    names = efu_names(output / reenabled.efu_name)
    assert r"\\server\share\c.txt" in names


@requires_plocate
def test_stale_temp_output_dirs_are_cleaned(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    stale = output / ".nas-file-indexer-stale123"
    stale.mkdir(parents=True)
    (stale / "leftover").write_text("x", encoding="utf-8")
    config = make_config(tmp_path, source, output, incremental=False, efu_prefix=r"\\server\share")

    run_once(config, logging.getLogger("test"))

    assert not stale.exists()


@requires_plocate
def test_daemon_retries_failed_initial_publish(tmp_path, monkeypatch) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    config = make_config(tmp_path, source, output)
    real_publish = incremental.publish_from_catalog
    attempts = 0

    def flaky_publish(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient startup publish failure")
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(incremental, "publish_from_catalog", flaky_publish)
    stop = threading.Event()
    errors: list[BaseException] = []

    def runner() -> None:
        try:
            run_incremental_daemon(config, logging.getLogger("test"), stop)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        assert wait_until(lambda: (output / config.efu_name).exists())
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []
    assert attempts >= 2


def test_build_plocate_db_rejects_missing_or_empty_db(tmp_path) -> None:
    list_path = tmp_path / "list.txt"
    list_path.write_text("/mnt/nas/a.txt\n", encoding="utf-8")
    script = tmp_path / "fake-build"
    script.write_text("#!/bin/sh\n: > \"$5\"\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)

    with pytest.raises(PlocateBuildError, match="invalid database"):
        build_plocate_db(list_path, tmp_path / "empty.db", str(script))

    missing_script = tmp_path / "fake-build-missing"
    missing_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    missing_script.chmod(0o755)
    with pytest.raises(PlocateBuildError, match="did not produce"):
        build_plocate_db(list_path, tmp_path / "missing.db", str(missing_script))
