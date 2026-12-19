from __future__ import annotations

import os
from pathlib import Path

import pytest

from nas_file_indexer.scanner import scan_tree


def test_scan_tree_is_sorted_and_skips_symlinks(tmp_path: Path) -> None:
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "c.txt").write_text("hello", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("ignored", encoding="utf-8")
    (tmp_path / "skip.tmp").write_text("tmp", encoding="utf-8")
    outside = tmp_path.parent / "outside-target.txt"
    outside.write_text("outside", encoding="utf-8")
    os.symlink(outside, tmp_path / "link.txt")

    entries = list(scan_tree(tmp_path, excludes=(".git", "*.tmp")))

    assert [(entry.rel_path, entry.is_dir) for entry in entries] == [
        ("a", True),
        ("a/c.txt", False),
        ("b.txt", False),
    ]
    file_entry = entries[1]
    assert file_entry.size == 5
    assert file_entry.mtime_ns > 0
    assert entries[0].size is None


def test_scan_tree_excludes_relative_paths_and_subtrees(tmp_path: Path) -> None:
    (tmp_path / "a" / "cache").mkdir(parents=True)
    (tmp_path / "a" / "keep.txt").write_text("keep", encoding="utf-8")
    (tmp_path / "a" / "cache" / "hidden.txt").write_text("hidden", encoding="utf-8")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "skip.txt").write_text("skip", encoding="utf-8")
    (tmp_path / "b" / "keep.txt").write_text("keep", encoding="utf-8")

    entries = list(scan_tree(tmp_path, exclude_paths=("a/cache", "b/skip.txt")))

    assert [entry.rel_path for entry in entries] == [
        "a",
        "a/keep.txt",
        "b",
        "b/keep.txt",
    ]


def test_scan_tree_handles_deep_tree_without_recursion(tmp_path: Path) -> None:
    current = tmp_path / "root"
    current.mkdir()
    depth = 1030
    for _ in range(depth):
        current = current / "d"
        current.mkdir()
    (current / "leaf.txt").write_text("leaf", encoding="utf-8")

    entries = list(scan_tree(tmp_path / "root"))

    assert len(entries) == depth + 1
    assert entries[-1].rel_path == "/".join(["d"] * depth + ["leaf.txt"])
    assert entries[-1].is_dir is False


def test_scan_tree_reports_errors_and_continues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "good.txt").write_text("ok", encoding="utf-8")
    (tmp_path / "bad").mkdir()
    real_scandir = os.scandir

    def fake_scandir(path):
        if Path(path).name == "bad":
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)
    errors: list[OSError] = []

    entries = list(scan_tree(tmp_path, on_error=errors.append))

    assert [entry.rel_path for entry in entries] == ["bad", "good.txt"]
    assert len(errors) == 1
    assert isinstance(errors[0], PermissionError)
