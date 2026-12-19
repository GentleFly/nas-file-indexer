from __future__ import annotations

import csv
import shutil
import subprocess
from pathlib import Path

import pytest

from nas_file_indexer.config import Config, Source
from nas_file_indexer.indexer import run_once
from nas_file_indexer.plocate import PlocateBuildError, build_plocate_db


def make_config(source: Path, output: Path, **overrides) -> Config:
    source_keys = (
        "plocate_prefix",
        "efu_prefix",
        "efu_relative",
        "efu_relative_prefix",
        "excludes",
        "exclude_paths",
    )
    source_overrides = {key: overrides.pop(key) for key in list(overrides) if key in source_keys}
    source_overrides.setdefault("plocate_prefix", "/mnt/nas/data")
    return Config(
        output_dir=output,
        sources=(Source(source_dir=source, **source_overrides),),
        **overrides,
    )

pytestmark = pytest.mark.skipif(
    shutil.which("plocate-build") is None or shutil.which("plocate") is None,
    reason="plocate-build/plocate are not installed",
)


def test_run_once_builds_plocate_and_efu(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    (source / "alice" / "docs").mkdir(parents=True)
    (source / "bob").mkdir(parents=True)
    (source / "alice" / "docs" / "report.pdf").write_text("pdf", encoding="utf-8")
    (source / "bob" / "Пример фильма.mp4").write_text("video", encoding="utf-8")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("ignored", encoding="utf-8")

    config = make_config(
        source,
        output,
        plocate_prefix="/mnt/nas/users",
        efu_enabled=True,
        efu_prefix=r"\\server\users",
    )
    stats = run_once(config)

    assert stats.files == 2
    assert stats.directories == 3
    assert stats.warnings == 0
    assert stats.plocate_db.exists()
    assert stats.efu_file is not None and stats.efu_file.exists()

    result = subprocess.run(
        ["plocate", "-d", str(stats.plocate_db), "-i", "фильм"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "/mnt/nas/users/bob/Пример фильма.mp4" in result.stdout.splitlines()

    with stats.efu_file.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    assert rows[0] == ["Filename", "Size", "Date Modified"]
    filenames = {row[0] for row in rows[1:]}
    assert r"\\server\users\alice\docs\report.pdf" in filenames
    assert r"\\server\users\bob\Пример фильма.mp4" in filenames
    assert r"\\server\users\alice\docs" + "\\" in filenames


def test_run_once_with_relative_efu(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    (source / "alice" / "docs").mkdir(parents=True)
    (source / "alice" / "docs" / "report.pdf").write_text("pdf", encoding="utf-8")

    config = make_config(
        source,
        output,
        plocate_prefix="/mnt/nas/users",
        efu_prefix="",
        efu_relative=True,
    )
    stats = run_once(config)

    assert stats.efu_file is not None
    with stats.efu_file.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    assert rows[0] == ["Filename", "Size", "Date Modified"]
    filenames = {row[0] for row in rows[1:]}
    assert r"alice\docs\report.pdf" in filenames
    assert r"alice\docs" + "\\" in filenames


def test_run_once_with_relative_efu_prefix(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    (source / "alice" / "docs").mkdir(parents=True)
    (source / "alice" / "docs" / "report.pdf").write_text("pdf", encoding="utf-8")

    config = make_config(
        source,
        output,
        plocate_prefix="/mnt/nas/users",
        efu_prefix="",
        efu_relative=True,
        efu_relative_prefix="..",
    )
    stats = run_once(config)

    assert stats.efu_file is not None
    with stats.efu_file.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    filenames = {row[0] for row in rows[1:]}
    assert r"..\alice\docs\report.pdf" in filenames
    assert r"..\alice\docs" + "\\" in filenames


def test_run_once_with_output_equal_source_excludes_its_artifacts(tmp_path: Path) -> None:
    source = tmp_path / "users"
    (source / "docs").mkdir(parents=True)
    (source / "docs" / "report.pdf").write_text("pdf", encoding="utf-8")
    config = make_config(
        source,
        source,
        plocate_prefix="/mnt/nas/users",
        efu_prefix="",
        efu_relative=True,
    )

    stats = run_once(config)

    assert stats.files == 1
    assert stats.directories == 1
    assert (source / config.plocate_name).exists()
    assert (source / config.efu_name).exists()
    assert stats.efu_file is not None
    rows = list(csv.reader(stats.efu_file.open(encoding="utf-8", newline="")))
    names = {row[0] for row in rows[1:]}
    assert r"docs\report.pdf" in names
    assert not any("plocate.db" in name for name in names)
    assert not any("files.efu" in name for name in names)


def test_run_once_with_output_inside_source_when_excluded(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "docs").mkdir(parents=True)
    (source / "docs" / "report.pdf").write_text("pdf", encoding="utf-8")
    output = source / "index"

    config = make_config(
        source,
        output,
        plocate_prefix="/mnt/nas/data",
        efu_prefix=r"\\server\share",
        exclude_paths=("index",),
    )
    stats = run_once(config)

    assert stats.files == 1
    assert stats.directories == 1
    assert output.joinpath(config.plocate_name).exists()
    assert stats.efu_file is not None
    rows = list(csv.reader(stats.efu_file.open(encoding="utf-8", newline="")))
    names = {row[0] for row in rows[1:]}
    assert r"\\server\share\docs\report.pdf" in names
    assert all("index" not in name.split("\\") for name in names)


def test_run_once_succeeds_when_chmod_is_not_permitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "one.txt").write_text("1", encoding="utf-8")
    config = make_config(
        source,
        output,
        plocate_prefix="/mnt/nas/data",
    )

    def deny_chmod(path, mode):
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr("nas_file_indexer.indexer.os.chmod", deny_chmod)
    stats = run_once(config)

    assert stats.plocate_db.exists()
    assert stats.efu_file is not None and stats.efu_file.exists()


def test_run_once_without_efu(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "one.txt").write_text("1", encoding="utf-8")

    config = make_config(
        source,
        output,
        plocate_prefix="/mnt/nas/data",
        efu_enabled=False,
    )
    stats = run_once(config)

    assert stats.plocate_db.exists()
    assert stats.efu_file is None
    assert not (output / config.efu_name).exists()


def test_missing_plocate_build_does_not_publish_indexes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "one.txt").write_text("1", encoding="utf-8")

    config = make_config(
        source,
        output,
        plocate_prefix="/mnt/nas/data",
        plocate_build="definitely-not-a-real-plocate-build",
    )
    with pytest.raises(PlocateBuildError):
        run_once(config)

    assert not (output / config.plocate_name).exists()
    assert not (output / config.efu_name).exists()


def test_build_plocate_db_rejects_bad_list_path(tmp_path: Path) -> None:
    with pytest.raises(PlocateBuildError):
        build_plocate_db(tmp_path / "missing.list", tmp_path / "out.db")
