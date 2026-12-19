from __future__ import annotations

import csv
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import pytest

from nas_file_indexer.__main__ import _make_config, build_parser, main
from nas_file_indexer.config import (
    Config,
    ConfigError,
    Source,
    load_config_file,
    parse_root_specs,
)
from nas_file_indexer.incremental import run_incremental_daemon, run_incremental_once
from nas_file_indexer.indexer import run_once

HAS_PLOCATE = shutil.which("plocate-build") is not None and shutil.which("plocate") is not None
requires_plocate = pytest.mark.skipif(
    not HAS_PLOCATE,
    reason="plocate-build/plocate are not installed",
)


def make_tree(root: Path, files: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def efu_rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(stream))


def write_toml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "indexer.toml"
    path.write_text(body, encoding="utf-8")
    return path


def make_multi_config(
    tmp_path: Path,
    first: Path,
    second: Path,
    **overrides,
) -> Config:
    sources = overrides.pop(
        "sources",
        (
            Source(
                source_dir=first,
                plocate_prefix="/mnt/nas/first",
                efu_prefix=r"\\server\first",
                name="first",
            ),
            Source(
                source_dir=second,
                plocate_prefix="/mnt/nas/second",
                efu_prefix=r"\\server\second",
                name="second",
            ),
        ),
    )
    values = dict(
        source_dir=first,
        output_dir=tmp_path / "output",
        plocate_prefix="/mnt/nas/first",
        efu_enabled=True,
        efu_prefix=r"\\server\first",
        incremental=True,
        interval_seconds=3600,
        publish_delay_seconds=0.05,
        sources=sources,
    )
    values.update(overrides)
    return Config(**values)


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_load_toml_config_with_multiple_sources(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    config_path = write_toml(
        tmp_path,
        f"""
output_dir = "{tmp_path / 'out'}"
efu_enabled = true
incremental = true
interval = "6h"
publish_delay = "2s"

[[sources]]
name = "first"
source = "{first}"
plocate_prefix = "/mnt/nas/first"
efu_prefix = '\\\\server\\first'
excludes = [".git", "*.tmp"]
exclude_paths = ["cache", "tmp"]

[[sources]]
name = "second"
source = "{second}"
plocate_prefix = "/mnt/nas/second"
efu_relative = true
efu_relative_prefix = ".."
excludes = []
exclude_paths = ["ignored/deep"]
""",
    )

    config = load_config_file(config_path)

    assert config.output_dir == tmp_path / "out"
    assert config.incremental is True
    assert config.interval_seconds == 6 * 3600
    assert config.publish_delay_seconds == 2
    pairs = config.iter_sources()
    assert [key for key, _ in pairs] == ["first", "second"]
    assert pairs[0][1].source_dir == first
    assert pairs[0][1].plocate_prefix == "/mnt/nas/first"
    assert pairs[0][1].excludes == (".git", "*.tmp")
    assert pairs[0][1].exclude_paths == ("cache", "tmp")
    assert pairs[1][1].plocate_prefix == "/mnt/nas/second"
    assert pairs[1][1].efu_relative is True
    assert pairs[1][1].efu_relative_prefix == ".."
    assert pairs[1][1].excludes == ()
    assert pairs[1][1].exclude_paths == ("ignored/deep",)


def test_toml_config_defaults_plocate_prefix_to_source(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    config_path = write_toml(
        tmp_path,
        f"""
output_dir = "{tmp_path / 'out'}"

[[sources]]
source = "{source}"
""",
    )

    config = load_config_file(config_path)

    assert config.iter_sources()[0][0] == "source-1"
    assert config.iter_sources()[0][1].plocate_prefix == str(source)


@pytest.mark.parametrize(
    ("body", "match"),
    [
        (
            """
output_dir = "{out}"
[[sources]]
source = "{source}"
unknown = true
""",
            "unknown key.*unknown",
        ),
        (
            """
output_dir = "{out}"
unknown_top = true
[[sources]]
source = "{source}"
""",
            "unknown key.*unknown_top",
        ),
        (
            """
output_dir = "{out}"
""",
            "at least one \\[\\[sources\\]\\]",
        ),
        (
            """
output_dir = "{out}"
[[sources]]
plocate_prefix = "/mnt/nas/source"
""",
            "missing required key 'source'",
        ),
        (
            """
output_dir = "{out}"
[[sources]]
source = "{source}"
excludes = ".git"
""",
            "array of strings",
        ),
        (
            """
output_dir = "{out}"
[[sources]]
source = "{source}"
exclude_paths = ["../escape"]
""",
            "exclude path must not contain",
        ),
        (
            """
output_dir = "{out}"
[[sources]]
source = "{source}"
name = "same"
[[sources]]
source = "{source}"
name = "same"
""",
            "duplicate source name",
        ),
    ],
)
def test_toml_config_rejects_invalid_input(tmp_path: Path, body: str, match: str) -> None:
    source = tmp_path / "source"
    source.mkdir()
    config_path = write_toml(
        tmp_path,
        body.format(out=tmp_path / "out", source=source),
    )

    with pytest.raises(ConfigError, match=match):
        load_config_file(config_path)


def test_toml_config_validates_each_source_output_conflict(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    output = second / "index"
    output.mkdir()
    config_path = write_toml(
        tmp_path,
        f"""
output_dir = "{output}"
[[sources]]
name = "first"
source = "{first}"
[[sources]]
name = "second"
source = "{second}"
exclude_paths = ["other"]
""",
    )

    with pytest.raises(ConfigError, match="inside source directory"):
        load_config_file(config_path)


@requires_plocate
def test_cli_config_file_builds_combined_indexes(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_tree(first, {"docs/report.pdf": "pdf"})
    make_tree(second, {"media/film.mp4": "video"})
    output = tmp_path / "output"
    config_path = write_toml(
        tmp_path,
        f"""
output_dir = "{output}"

[[sources]]
name = "first"
source = "{first}"
plocate_prefix = "/mnt/nas/first"
efu_prefix = '\\\\server\\first'

[[sources]]
name = "second"
source = "{second}"
plocate_prefix = "/mnt/nas/second"
efu_prefix = '\\\\server\\second'
""",
    )

    code = main(["--config", str(config_path), "--once"])

    assert code == 0
    result = subprocess.run(
        ["plocate", "-d", str(output / "plocate.db"), "-i", "report"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "/mnt/nas/first/docs/report.pdf" in result.stdout.splitlines()

    rows = efu_rows(output / "files.efu")
    names = {row[0] for row in rows[1:]}
    assert r"\\server\first\docs\report.pdf" in names
    assert r"\\server\second\media\film.mp4" in names
    assert rows[0] == ["Filename", "Size", "Date Modified"]


@requires_plocate
def test_config_file_env_var_and_incremental_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_tree(first, {"docs/report.pdf": "pdf"})
    make_tree(second, {"media/film.mp4": "video"})
    output = tmp_path / "output"
    config_path = write_toml(
        tmp_path,
        f"""
output_dir = "{output}"
incremental = true

[[sources]]
name = "first"
source = "{first}"
plocate_prefix = "/mnt/nas/first"
efu_prefix = '\\\\server\\first'

[[sources]]
name = "second"
source = "{second}"
plocate_prefix = "/mnt/nas/second"
efu_prefix = '\\\\server\\second'
""",
    )
    monkeypatch.setenv("CONFIG_FILE", str(config_path))

    code = main(["--once"])

    assert code == 0
    assert (output / "catalog.sqlite3").exists()
    rows = efu_rows(output / "files.efu")
    assert rows[0] == ["Filename"]
    names = {row[0] for row in rows[1:]}
    assert r"\\server\first\docs\report.pdf" in names
    assert r"\\server\second\media\film.mp4" in names


def test_config_file_rejects_mixed_legacy_options_and_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    config_path = write_toml(
        tmp_path,
        f"""
output_dir = "{tmp_path / 'out'}"
[[sources]]
source = "{source}"
""",
    )

    args = build_parser().parse_args(["--config", str(config_path), "--source", str(source)])
    with pytest.raises(ConfigError, match="cannot combine config file.*--source"):
        _make_config(args)

    args = build_parser().parse_args(["--config", str(config_path), "--root", f"source={source}"])
    with pytest.raises(ConfigError, match="cannot combine a config file with --root"):
        _make_config(args)

    monkeypatch.setenv("SOURCE_DIR", str(source))
    args = build_parser().parse_args(["--config", str(config_path)])
    with pytest.raises(ConfigError, match="cannot combine config file.*SOURCE_DIR"):
        _make_config(args)

    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "out"))
    code = main(["--config", str(config_path), "--once"])
    assert code == 2


def test_parse_root_specs_supports_values_and_lists(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    sources = parse_root_specs(
        [
            (
                f"name=first,source={first},plocate_prefix=/mnt/nas/first,"
                r"efu_prefix=\\server\first,excludes=.git;*.tmp,exclude_paths=cache;tmp"
            ),
            (
                f"source={second},efu_relative=true,efu_relative_prefix=..,"
                "excludes=,exclude_paths=ignored/deep"
            ),
        ]
    )

    assert len(sources) == 2
    assert sources[0].name == "first"
    assert sources[0].plocate_prefix == "/mnt/nas/first"
    assert sources[0].efu_prefix == r"\\server\first"
    assert sources[0].excludes == (".git", "*.tmp")
    assert sources[0].exclude_paths == ("cache", "tmp")
    assert sources[1].name == ""
    assert sources[1].plocate_prefix == str(second)
    assert sources[1].efu_relative is True
    assert sources[1].efu_relative_prefix == ".."
    assert sources[1].excludes == ()
    assert sources[1].exclude_paths == ("ignored/deep",)


def test_parse_root_specs_rejects_invalid_syntax() -> None:
    with pytest.raises(ConfigError, match="requires source"):
        parse_root_specs(["plocate_prefix=/mnt/nas/data"])
    with pytest.raises(ConfigError, match="unknown key"):
        parse_root_specs(["source=/tmp/data,unknown=1"])
    with pytest.raises(ConfigError, match="repeats key"):
        parse_root_specs(["source=/tmp/data,source=/tmp/other"])
    with pytest.raises(ConfigError, match="true or false"):
        parse_root_specs(["source=/tmp/data,efu_relative=maybe"])


@requires_plocate
def test_cli_root_options_and_mixed_legacy_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_tree(first, {"docs/report.pdf": "pdf", "ignored/skip.txt": "skip"})
    make_tree(second, {"docs/report.pdf": "other", "cache/keep.txt": "keep"})
    output = tmp_path / "output"

    code = main(
        [
            "--output",
            str(output),
            "--root",
            (
                f"name=first,source={first},plocate_prefix=/mnt/nas/first,"
                r"efu_prefix=\\server\first,exclude_paths=ignored"
            ),
            "--root",
            (
                f"name=second,source={second},plocate_prefix=/mnt/nas/second,"
                r"efu_prefix=\\server\second,excludes=cache"
            ),
            "--once",
        ]
    )

    assert code == 0
    rows = efu_rows(output / "files.efu")
    names = {row[0] for row in rows[1:]}
    assert r"\\server\first\docs\report.pdf" in names
    assert r"\\server\second\docs\report.pdf" in names
    assert r"\\server\first\ignored\skip.txt" not in names
    assert r"\\server\second\cache\keep.txt" not in names

    args = build_parser().parse_args(
        ["--root", f"source={first}", "--source", str(second)]
    )
    with pytest.raises(ConfigError, match="cannot combine --root.*--source"):
        _make_config(args)

    monkeypatch.setenv("SOURCE_DIR", str(second))
    args = build_parser().parse_args(["--root", f"source={first}"])
    with pytest.raises(ConfigError, match="cannot combine --root.*SOURCE_DIR"):
        _make_config(args)


@requires_plocate
def test_multi_root_full_scan_uses_per_source_prefixes_and_filters(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_tree(
        first,
        {
            "docs/report.pdf": "pdf",
            "cache/hidden.txt": "hidden",
            ".git/config": "ignored",
        },
    )
    make_tree(
        second,
        {
            "docs/report.pdf": "other pdf",
            "cache/keep.txt": "keep",
            "notes.txt": "notes",
        },
    )
    config = make_multi_config(
        tmp_path,
        first,
        second,
        incremental=False,
        sources=(
            Source(
                source_dir=first,
                plocate_prefix="/mnt/nas/first",
                efu_prefix=r"\\server\first",
                excludes=(".git",),
                exclude_paths=("cache",),
                name="first",
            ),
            Source(
                source_dir=second,
                plocate_prefix="/mnt/nas/second",
                efu_prefix=r"\\server\second",
                excludes=(),
                exclude_paths=(),
                name="second",
            ),
        ),
    )

    stats = run_once(config)

    assert stats.files == 4
    assert stats.directories == 3
    query = subprocess.run(
        ["plocate", "-d", str(stats.plocate_db), "-i", "report"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert query.returncode == 0, query.stderr
    found = set(query.stdout.splitlines())
    assert "/mnt/nas/first/docs/report.pdf" in found
    assert "/mnt/nas/second/docs/report.pdf" in found

    names = {row[0] for row in efu_rows(stats.efu_file)[1:]}
    assert r"\\server\first\docs\report.pdf" in names
    assert r"\\server\second\docs\report.pdf" in names
    assert r"\\server\second\cache\keep.txt" in names
    assert r"\\server\first\cache\hidden.txt" not in names
    assert not any(".git" in name for name in names)


@requires_plocate
def test_multi_root_full_scan_supports_mixed_relative_efu_prefixes(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_tree(first, {"docs/report.pdf": "pdf"})
    make_tree(second, {"media/film.mp4": "video"})
    output = tmp_path / "index"
    config = make_multi_config(
        tmp_path,
        first,
        second,
        output_dir=output,
        incremental=False,
        sources=(
            Source(
                source_dir=first,
                plocate_prefix="/mnt/nas/first",
                efu_relative=True,
                efu_relative_prefix="..",
                name="first",
            ),
            Source(
                source_dir=second,
                plocate_prefix="/mnt/nas/second",
                efu_prefix=r"\\server\second",
                name="second",
            ),
        ),
    )

    stats = run_once(config)

    names = {row[0] for row in efu_rows(stats.efu_file)[1:]}
    assert r"..\docs\report.pdf" in names
    assert r"\\server\second\media\film.mp4" in names


@requires_plocate
def test_multi_root_incremental_preserves_per_root_catalog_namespaces(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_tree(first, {"shared/item.txt": "first", "only-first.txt": "one"})
    make_tree(second, {"shared/item.txt": "second", "only-second.txt": "two"})
    config = make_multi_config(tmp_path, first, second)

    first_stats = run_incremental_once(config)

    assert first_stats.initialized is True
    assert first_stats.entries == 6
    assert first_stats.files == 4
    assert first_stats.directories == 2
    names = {row[0] for row in efu_rows(first_stats.efu_file)[1:]}
    assert names == {
        r"\\server\first\shared" + "\\",
        r"\\server\second\shared" + "\\",
        r"\\server\first\shared\item.txt",
        r"\\server\first\only-first.txt",
        r"\\server\second\shared\item.txt",
        r"\\server\second\only-second.txt",
    }

    (first / "only-first.txt").unlink()
    second_stats = run_incremental_once(config)

    assert second_stats.initialized is False
    assert second_stats.changed is True
    assert second_stats.published is True
    assert second_stats.scanned_directories == ("",)
    names = {row[0] for row in efu_rows(config.output_dir / config.efu_name)[1:]}
    assert r"\\server\first\only-first.txt" not in names
    assert r"\\server\second\only-second.txt" in names
    assert r"\\server\second\shared\item.txt" in names

    (second / "shared" / "new.txt").write_text("new", encoding="utf-8")
    third_stats = run_incremental_once(config)

    assert third_stats.initialized is False
    assert third_stats.changed is True
    assert third_stats.scanned_directories == ("shared",)
    names = {row[0] for row in efu_rows(config.output_dir / config.efu_name)[1:]}
    assert r"\\server\second\shared\new.txt" in names
    assert r"\\server\first\shared\item.txt" in names

    updated_config = make_multi_config(
        tmp_path,
        first,
        second,
        output_dir=config.output_dir,
        sources=(
            config.sources[0],
            Source(
                source_dir=second,
                plocate_prefix="/mnt/nas/second-v2",
                efu_prefix=r"\\server\second-v2",
                name="second",
            ),
        ),
    )
    fourth_stats = run_incremental_once(updated_config)

    assert fourth_stats.initialized is False
    assert fourth_stats.changed is True
    assert fourth_stats.published is True
    names = {row[0] for row in efu_rows(config.output_dir / config.efu_name)[1:]}
    assert r"\\server\second-v2\shared\new.txt" in names
    assert r"\\server\first\shared\item.txt" in names


@requires_plocate
def test_toml_multi_root_allows_output_inside_excluded_source_subdir(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_tree(first, {"docs/report.pdf": "pdf"})
    make_tree(second, {"media/film.mp4": "video"})
    output = first / "index"
    output.mkdir(parents=True)
    config_path = write_toml(
        tmp_path,
        f"""
output_dir = "{output}"
[[sources]]
name = "first"
source = "{first}"
plocate_prefix = "/mnt/nas/first"
efu_prefix = '\\\\server\\first'
exclude_paths = ["index"]

[[sources]]
name = "second"
source = "{second}"
plocate_prefix = "/mnt/nas/second"
efu_prefix = '\\\\server\\second'
""",
    )

    config = load_config_file(config_path)
    stats = run_once(config)

    assert stats.files == 2
    names = {row[0] for row in efu_rows(stats.efu_file)[1:]}
    assert not any("index" in name for name in names)
    assert r"\\server\first\docs\report.pdf" in names
    assert r"\\server\second\media\film.mp4" in names


@requires_plocate
def test_multi_root_incremental_daemon_publishes_live_change_in_second_root(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    make_tree(first, {"docs/report.pdf": "pdf"})
    make_tree(second, {"media/film.mp4": "video"})
    config = make_multi_config(tmp_path, first, second)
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
        assert wait_until(lambda: (config.output_dir / config.efu_name).exists())
        (second / "media" / "live.txt").write_text("live", encoding="utf-8")
        found = wait_until(
            lambda: r"\\server\second\media\live.txt"
            in {row[0] for row in efu_rows(config.output_dir / config.efu_name)[1:]}
        )
        assert found, "live change in second root was not published by daemon"
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []
