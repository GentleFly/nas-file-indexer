from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

import pytest

from nas_file_indexer.__main__ import _make_config, build_parser
from nas_file_indexer.config import (
    Config,
    ConfigError,
    Source,
    load_config_file,
    normalize_exclude_paths,
    parse_duration,
)
from nas_file_indexer.efu import format_timestamp
from nas_file_indexer.incremental import run_incremental_once
from nas_file_indexer.indexer import run_once


def test_exclude_paths_reject_windows_absolute_and_control_chars() -> None:
    for bad in (r"\index", r"\\server\share", r"C:\index", "a\x00b", "a\tb"):
        with pytest.raises(ConfigError):
            normalize_exclude_paths([bad])


def test_parse_duration_rejects_overflow() -> None:
    with pytest.raises(ConfigError):
        parse_duration("9" * 1000)


def test_config_rejects_bad_names_prefixes_and_empty_build(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    base_source = dict(source_dir=source, plocate_prefix="/mnt/nas/data")
    for field, value in (
        ("plocate_name", "   "),
        ("efu_name", " files.efu"),
        ("catalog_name", "bad\nname"),
        ("plocate_build", "   "),
        ("plocate_prefix", " /mnt/nas/data"),
        ("efu_prefix", "\\server\\share\n"),
    ):
        if field in {"plocate_prefix", "efu_prefix"}:
            config = Config(
                output_dir=tmp_path / "out",
                sources=(Source(**{**base_source, field: value}),),
            )
        else:
            config = Config(
                output_dir=tmp_path / "out",
                sources=(Source(**base_source),),
                **{field: value},
            )
        with pytest.raises(ConfigError):
            config.validate()


def test_toml_invalid_utf8_and_empty_paths_are_config_errors(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    invalid = tmp_path / "invalid.toml"
    invalid.write_bytes(b'output_dir = "\xff"\n')
    with pytest.raises(ConfigError):
        load_config_file(invalid)

    empty_output = tmp_path / "empty-output.toml"
    empty_output.write_text('output_dir = "   "\n[[sources]]\nsource = "/tmp"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="output_dir"):
        load_config_file(empty_output)

    spaced_source = tmp_path / "spaced-source.toml"
    spaced_source.write_text(
        f'output_dir = "{tmp_path / "out"}"\n[[sources]]\nsource = " {source} "\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="source"):
        load_config_file(spaced_source)


def test_cli_requires_config_file(tmp_path, monkeypatch) -> None:
    with pytest.raises(ConfigError, match="--config"):
        _make_config(build_parser().parse_args(["--config", ""]))

    monkeypatch.delenv("CONFIG_FILE", raising=False)
    with pytest.raises(ConfigError, match="configuration file is required"):
        _make_config(build_parser().parse_args([]))

    monkeypatch.setenv("CONFIG_FILE", "")
    with pytest.raises(ConfigError, match="CONFIG_FILE"):
        _make_config(build_parser().parse_args([]))

    monkeypatch.setenv("CONFIG_FILE", str(tmp_path / "missing.toml"))
    with pytest.raises(ConfigError, match="cannot read config file"):
        _make_config(build_parser().parse_args([]))


def test_timestamp_truncates_and_handles_out_of_range() -> None:
    expected = datetime.fromtimestamp(1_797_630_000, tz=timezone.utc)
    assert format_timestamp(1_797_630_000_999_999_999) == expected.isoformat(timespec="seconds").replace("+00:00", "Z")
    assert format_timestamp(10**25) == ""
    assert format_timestamp(-(10**30)) == ""


def test_non_utf8_and_newline_names_are_skipped_not_fatal(tmp_path, caplog) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "good.txt").write_text("ok", encoding="utf-8")
    bad_utf8 = os.path.join(os.fsencode(source), b"bad_\xff.txt")
    fd = os.open(bad_utf8, os.O_CREAT | os.O_WRONLY, 0o644)
    os.write(fd, b"bad")
    os.close(fd)
    (source / "line1\nline2.txt").write_text("nl", encoding="utf-8")

    config = Config(
        output_dir=output,
        sources=(
            Source(
                source_dir=source,
                plocate_prefix="/mnt/nas/data",
                efu_prefix=r"\\server\share",
            ),
        ),
        incremental=True,
    )
    with caplog.at_level(logging.WARNING):
        stats = run_incremental_once(config, logging.getLogger("test"))
    assert stats.files == 1
    assert stats.directories == 0
    text = (output / config.efu_name).read_text(encoding="utf-8")
    assert "good.txt" in text
    assert "bad_" not in text
    assert "line1" not in text

    full_config = Config(
        output_dir=tmp_path / "full-output",
        sources=(
            Source(
                source_dir=source,
                plocate_prefix="/mnt/nas/data",
                efu_prefix=r"\\server\share",
            ),
        ),
    )
    full = run_once(full_config, logging.getLogger("test"))
    assert full.files == 1
    assert full.warnings == 2
    full_text = (tmp_path / "full-output" / full_config.efu_name).read_text(encoding="utf-8")
    assert "good.txt" in full_text
    assert "line1" not in full_text


def test_output_equal_source_still_excludes_efu_when_disabled(tmp_path) -> None:
    source = tmp_path / "users"
    source.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")

    with_efu = Config(
        output_dir=source,
        sources=(
            Source(
                source_dir=source,
                plocate_prefix="/mnt/nas/users",
                efu_prefix=r"\\server\users",
            ),
        ),
        efu_enabled=True,
    )
    run_once(with_efu, logging.getLogger("test"))
    assert (source / with_efu.efu_name).exists()

    without_efu = Config(
        output_dir=source,
        sources=(
            Source(
                source_dir=source,
                plocate_prefix="/mnt/nas/users",
            ),
        ),
        efu_enabled=False,
    )
    stats = run_once(without_efu, logging.getLogger("test"))
    assert stats.files == 1
    assert stats.directories == 0
    text = (source / without_efu.plocate_name).read_text(encoding="utf-8", errors="ignore")
    assert "files.efu" not in text
