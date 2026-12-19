from __future__ import annotations

import logging
import sqlite3

import pytest

from nas_file_indexer.catalog import Catalog, CatalogEntry, CatalogError
from nas_file_indexer.config import Config, ConfigError, Source
from nas_file_indexer.incremental import run_incremental_once
from nas_file_indexer.indexer import AlreadyRunningError, output_lock


def test_catalog_parent_queries_use_parent_path_indexes(tmp_path) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    try:
        assert catalog.conn.execute("PRAGMA temp_store").fetchone()[0] == 2
        for query in (
            "EXPLAIN QUERY PLAN SELECT path, parent, is_dir, size, mtime_ns, ctime_ns "
            "FROM entries WHERE root = ? AND parent = ? ORDER BY path",
            "EXPLAIN QUERY PLAN SELECT path FROM dirs WHERE root = ? AND parent = ? ORDER BY path",
        ):
            plan = " ".join(str(row[-1]) for row in catalog.conn.execute(query, ("root", "")))
            assert "root_parent_path_idx" in plan
            assert "SCAN " not in plan
    finally:
        catalog.close()


def test_catalog_migrates_legacy_schema_with_memory_temp_store(tmp_path) -> None:
    path = tmp_path / "catalog.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE entries (
            root TEXT NOT NULL,
            path TEXT NOT NULL,
            parent TEXT NOT NULL,
            is_dir INTEGER NOT NULL,
            size INTEGER,
            mtime_ns INTEGER NOT NULL,
            ctime_ns INTEGER NOT NULL,
            PRIMARY KEY (root, path)
        );
        CREATE INDEX entries_root_parent_idx ON entries(root, parent);
        CREATE TABLE dirs (
            root TEXT NOT NULL,
            path TEXT NOT NULL,
            parent TEXT,
            mtime_ns INTEGER NOT NULL,
            ctime_ns INTEGER NOT NULL,
            PRIMARY KEY (root, path)
        );
        CREATE INDEX dirs_root_parent_idx ON dirs(root, parent);
        INSERT INTO meta(key, value) VALUES('schema_version', '2');
        """
    )
    conn.executemany(
        "INSERT INTO entries(root, path, parent, is_dir, size, mtime_ns, ctime_ns) "
        "VALUES('r', ?, ?, ?, ?, ?, ?)",
        [(f"dir-{i}/file-{i}", f"dir-{i}", 0, i, i, i) for i in range(5000)],
    )
    conn.commit()
    conn.close()

    catalog = Catalog(path)
    try:
        assert catalog.conn.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert {"inode", "device"} <= catalog._column_names("dirs")
        indexes = {
            row[0]
            for row in catalog.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert "entries_root_parent_path_idx" in indexes
        assert "dirs_root_parent_path_idx" in indexes
        for query in (
            "EXPLAIN QUERY PLAN SELECT path, parent, is_dir, size, mtime_ns, ctime_ns "
            "FROM entries WHERE root = ? AND parent = ? ORDER BY path",
            "EXPLAIN QUERY PLAN SELECT path FROM dirs WHERE root = ? AND parent = ? ORDER BY path",
        ):
            plan = " ".join(str(row[-1]) for row in catalog.conn.execute(query, ("r", "")))
            assert "root_parent_path_idx" in plan
            assert "SCAN " not in plan
    finally:
        catalog.close()


def test_catalog_delete_subtree_is_case_sensitive(tmp_path) -> None:
    catalog = Catalog(tmp_path / "catalog.sqlite3")
    try:
        for path, parent, is_dir in (
            ("Foo", "", True),
            ("Foo/x.txt", "Foo", False),
            ("foo", "", True),
            ("foo/y.txt", "foo", False),
            ("foo/sub", "foo", True),
            ("foo/sub/z.txt", "foo/sub", False),
        ):
            catalog.upsert_entry(
                CatalogEntry(path, parent, is_dir, None if is_dir else 1, 1, 1),
                root="r",
            )
            if is_dir:
                catalog.upsert_dir(path, parent, 1, 1, root="r")
        catalog.conn.commit()

        catalog.delete_subtree("Foo", root="r")
        catalog.conn.commit()

        assert catalog.get_entry("Foo", root="r") is None
        assert catalog.get_entry("Foo/x.txt", root="r") is None
        for path in ("foo", "foo/y.txt", "foo/sub", "foo/sub/z.txt"):
            assert catalog.get_entry(path, root="r") is not None, path
    finally:
        catalog.close()


def test_output_lock_rejects_symlink(tmp_path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("safe", encoding="utf-8")
    lock_path = tmp_path / ".nas-file-indexer.lock"
    lock_path.symlink_to(victim)

    with pytest.raises(AlreadyRunningError, match="cannot open lock file"):
        with output_lock(lock_path):
            pass

    assert victim.read_text(encoding="utf-8") == "safe"


def test_catalog_rejects_symlink_path_and_sidecars(tmp_path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("safe", encoding="utf-8")
    catalog_path = tmp_path / "catalog.sqlite3"
    catalog_path.symlink_to(victim)

    with pytest.raises(CatalogError, match="not a regular file"):
        Catalog(catalog_path)
    assert victim.read_text(encoding="utf-8") == "safe"

    catalog_path.unlink()
    catalog_path.write_bytes(b"not-a-db")
    (tmp_path / "catalog.sqlite3-journal").symlink_to(victim)
    with pytest.raises(CatalogError, match="not a regular file"):
        Catalog(catalog_path)
    assert victim.read_text(encoding="utf-8") == "safe"


def test_config_rejects_internal_artifact_names(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for field in ("plocate_name", "efu_name", "catalog_name"):
        with pytest.raises(ConfigError, match="internal indexer artifact"):
            Config(
                output_dir=tmp_path / "out",
                sources=(Source(source_dir=source, plocate_prefix="/mnt/nas/data"),),
                **{field: ".nas-file-indexer.lock"},
            ).validate()
    with pytest.raises(ConfigError, match="internal indexer artifact"):
        Config(
            output_dir=tmp_path / "out",
            sources=(Source(source_dir=source, plocate_prefix="/mnt/nas/data"),),
            plocate_name=".nas-file-indexer-temp",
        ).validate()


def test_incremental_removes_unsafe_catalog_path_without_touching_outside(tmp_path) -> None:
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    (source / "good.txt").write_text("good", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    config = Config(
        output_dir=output,
        sources=(Source(source_dir=source, plocate_prefix="/mnt/nas/source", name="default"),),
        incremental=True,
    )
    run_incremental_once(config, logging.getLogger("test"))

    catalog_path = output / config.catalog_name
    catalog = Catalog(catalog_path)
    try:
        catalog.upsert_dir("../outside", "", 0, 0, root="default")
        catalog.upsert_entry(
            CatalogEntry("../outside/secret.txt", "../outside", False, 1, 1, 1),
            root="default",
        )
        catalog.conn.commit()
    finally:
        catalog.close()

    stats = run_incremental_once(config, logging.getLogger("test"))

    assert stats.changed is True
    assert "secret.txt" not in (output / config.efu_name).read_text(encoding="utf-8")
    catalog = Catalog(catalog_path)
    try:
        assert catalog.get_dir("../outside", root="default") is None
        assert catalog.get_entry("../outside/secret.txt", root="default") is None
    finally:
        catalog.close()
