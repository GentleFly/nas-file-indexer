from __future__ import annotations

import csv
import io
from datetime import datetime, timezone

import pytest

from nas_file_indexer.config import (
    DEFAULT_EXCLUDES,
    Config,
    ConfigError,
    is_path_excluded,
    normalize_exclude_paths,
    parse_duration,
)
from nas_file_indexer.efu import efu_row, format_efu_path, format_timestamp, render_efu
from nas_file_indexer.plocate import format_plocate_path
from nas_file_indexer.scanner import TreeEntry


def test_parse_duration() -> None:
    assert parse_duration("30m") == 1800
    assert parse_duration("6h") == 21600
    assert parse_duration("24h") == 86400
    assert parse_duration("1d") == 86400
    assert parse_duration("45") == 45


def test_parse_duration_rejects_invalid() -> None:
    with pytest.raises(ConfigError):
        parse_duration("forever")
    with pytest.raises(ConfigError):
        parse_duration("0h")
    with pytest.raises(ConfigError):
        parse_duration("-1h")


def test_config_rejects_output_inside_source(tmp_path) -> None:
    config = Config(
        source_dir=tmp_path,
        output_dir=tmp_path / "index",
        plocate_prefix="/mnt/nas/data",
    )
    with pytest.raises(ConfigError, match="inside source directory"):
        config.validate()


def test_config_requires_efu_prefix(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    config = Config(
        source_dir=source,
        output_dir=tmp_path / "index",
        plocate_prefix="/mnt/nas/data",
        efu_prefix="  ",
    )
    with pytest.raises(ConfigError, match="EFU_PREFIX"):
        config.validate()


def test_config_rejects_catalog_name_conflicts(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    config = Config(
        source_dir=source,
        output_dir=tmp_path / "index",
        plocate_prefix="/mnt/nas/data",
        catalog_name="plocate.db",
    )
    with pytest.raises(ConfigError, match="CATALOG_NAME"):
        config.validate()


def test_config_allows_relative_efu_without_prefix(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    config = Config(
        source_dir=source,
        output_dir=tmp_path / "index",
        plocate_prefix="/mnt/nas/data",
        efu_prefix="",
        efu_relative=True,
    )
    config.validate()


def test_config_relative_efu_prefix_validation(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    base = dict(
        source_dir=source,
        output_dir=tmp_path / "index",
        plocate_prefix="/mnt/nas/data",
        efu_prefix="",
        efu_relative=True,
    )
    Config(**base, efu_relative_prefix="..").validate()
    with pytest.raises(ConfigError, match="EFU_RELATIVE_PREFIX"):
        Config(**base, efu_relative_prefix="/absolute").validate()
    with pytest.raises(ConfigError, match="EFU_RELATIVE_PREFIX"):
        Config(**base, efu_relative_prefix=r"\\server\share").validate()
    with pytest.raises(ConfigError, match="EFU_RELATIVE_PREFIX"):
        Config(
            **{
                **base,
                "efu_relative": False,
                "efu_prefix": r"\\server\share",
            },
            efu_relative_prefix="..",
        ).validate()


def test_normalize_exclude_paths_and_matching() -> None:
    assert normalize_exclude_paths(["index/", "alexey/cache", "", "alexey/cache"]) == (
        "index",
        "alexey/cache",
    )
    assert is_path_excluded("alexey/cache", ("alexey/cache",)) is True
    assert is_path_excluded("alexey/cache/sub/file.txt", ("alexey/cache",)) is True
    assert is_path_excluded("alexey/cache2/file.txt", ("alexey/cache",)) is False
    with pytest.raises(ConfigError):
        normalize_exclude_paths(["../etc"])
    with pytest.raises(ConfigError):
        normalize_exclude_paths(["."])
    with pytest.raises(ConfigError):
        normalize_exclude_paths(["/absolute/path"])


def test_config_allows_output_inside_source_only_when_excluded(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    output = source / "index"
    config = Config(
        source_dir=source,
        output_dir=output,
        plocate_prefix="/mnt/nas/data",
    )
    with pytest.raises(ConfigError, match="EXCLUDE_PATHS"):
        config.validate()

    excluded = Config(
        source_dir=source,
        output_dir=output,
        plocate_prefix="/mnt/nas/data",
        exclude_paths=("index",),
    )
    excluded.validate()


def test_config_allows_output_equal_source_and_auto_excludes_artifacts(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    config = Config(
        source_dir=source,
        output_dir=source,
        plocate_prefix="/mnt/nas/data",
        efu_relative=True,
        efu_prefix="",
    )
    config.validate()

    excluded = config.effective_exclude_paths()
    assert "plocate.db" in excluded
    assert "files.efu" in excluded
    assert "catalog.sqlite3" in excluded
    assert ".nas-file-indexer.lock" in excluded
    assert ".nas-file-indexer-*" in config.effective_excludes()


def test_config_separate_output_does_not_auto_exclude_artifacts(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    config = Config(
        source_dir=source,
        output_dir=tmp_path / "index",
        plocate_prefix="/mnt/nas/data",
    )
    assert config.effective_exclude_paths() == ()
    assert ".nas-file-indexer-*" not in config.effective_excludes()


def test_default_excludes() -> None:
    assert DEFAULT_EXCLUDES == (".git", ".hg", ".svn")


def test_format_plocate_path() -> None:
    assert format_plocate_path("/mnt/nas/users", "alexey/docs/file.txt") == "/mnt/nas/users/alexey/docs/file.txt"
    assert format_plocate_path("/mnt/nas/users/", "alexey") == "/mnt/nas/users/alexey"
    assert format_plocate_path("/", "etc/hosts") == "/etc/hosts"


def test_format_efu_path() -> None:
    assert format_efu_path(r"\\server\share", "docs/file.txt", False) == r"\\server\share\docs\file.txt"
    assert format_efu_path(r"\\server\share\\", "docs", True) == r"\\server\share\docs" + "\\"
    assert format_efu_path("U:", "docs/file.txt", False) == r"U:\docs\file.txt"
    assert format_efu_path("U:", "docs", True) == r"U:\docs" + "\\"


def test_format_timestamp() -> None:
    moment = datetime(2026, 12, 17, 1, 2, 3, tzinfo=timezone.utc)
    assert format_timestamp(int(moment.timestamp() * 1_000_000_000)) == "2026-12-17T01:02:03Z"


def test_efu_row_and_csv_escaping() -> None:
    moment = datetime(2026, 12, 17, 1, 2, 3, tzinfo=timezone.utc)
    entry = TreeEntry('dir/a,b"c.txt', False, 12, int(moment.timestamp() * 1_000_000_000))
    row = efu_row(entry, r"\\server\share")
    assert row == (r'\\server\share\dir\a,b"c.txt', "12", "2026-12-17T01:02:03Z")

    rendered = render_efu([entry], r"\\server\share")
    parsed = list(csv.reader(io.StringIO(rendered)))
    assert parsed[0] == ["Filename", "Size", "Date Modified"]
    assert parsed[1] == [r'\\server\share\dir\a,b"c.txt', "12", "2026-12-17T01:02:03Z"]


def test_efu_directory_has_empty_size_and_trailing_backslash() -> None:
    entry = TreeEntry("docs", True, None, 0)
    filename, size, _ = efu_row(entry, r"\\server\share")
    assert filename == r"\\server\share\docs" + "\\"
    assert size == ""


def test_efu_filename_only_mode() -> None:
    entries = [
        TreeEntry("docs", True, None, 0),
        TreeEntry("docs/file.txt", False, 5, 0),
    ]
    rendered = render_efu(entries, r"\\server\share", filename_only=True)
    parsed = list(csv.reader(io.StringIO(rendered)))
    assert parsed == [
        ["Filename"],
        [r"\\server\share\docs" + "\\"],
        [r"\\server\share\docs\file.txt"],
    ]
