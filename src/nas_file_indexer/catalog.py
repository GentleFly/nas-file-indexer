from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


class CatalogError(RuntimeError):
    """Invalid or unsafe catalog storage path."""


@dataclass(frozen=True)
class CatalogEntry:
    path: str
    parent: str
    is_dir: bool
    size: int | None
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True)
class DirectoryState:
    path: str
    parent: str | None
    mtime_ns: int
    ctime_ns: int
    inode: int = 0
    device: int = 0


def _ensure_regular_catalog_files(path: Path) -> None:
    candidates = [path] + [path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm")]
    for candidate in candidates:
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise CatalogError(f"catalog path is not a regular file: {candidate}")


class Catalog:
    """Persistent filename catalog backed by SQLite.

    Entries are namespaced by a stable source key so multiple source trees can
    share one catalog database without path collisions.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        _ensure_regular_catalog_files(path)
        self.conn = sqlite3.connect(str(path))
        # Keep SQLite temporary indexes/sorts in memory so catalog operation
        # also works in read-only containers without a writable /tmp.
        self.conn.execute("PRAGMA temp_store = MEMORY")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._create_schema()

    def _column_names(self, table: str) -> set[str]:
        rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(row[1]) for row in rows}

    def _create_schema(self) -> None:
        with self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            for table in ("entries", "dirs"):
                columns = self._column_names(table)
                if columns and ("root" not in columns or (table == "dirs" and not {"inode", "device"} <= columns)):
                    # Older catalogs are a rebuildable cache.
                    self.conn.execute(f"DROP TABLE {table}")
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dirs (
                    root TEXT NOT NULL,
                    path TEXT NOT NULL,
                    parent TEXT,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL,
                    inode INTEGER NOT NULL DEFAULT 0,
                    device INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (root, path)
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS entries (
                    root TEXT NOT NULL,
                    path TEXT NOT NULL,
                    parent TEXT NOT NULL,
                    is_dir INTEGER NOT NULL,
                    size INTEGER,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL,
                    PRIMARY KEY (root, path)
                )
                """
            )
            self.conn.execute("DROP INDEX IF EXISTS entries_root_parent_idx")
            self.conn.execute("DROP INDEX IF EXISTS dirs_root_parent_idx")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS entries_root_parent_path_idx ON entries(root, parent, path)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS dirs_root_parent_path_idx ON dirs(root, parent, path)"
            )

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        try:
            yield
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def clear(self) -> None:
        self.conn.execute("DELETE FROM entries")
        self.conn.execute("DELETE FROM dirs")

    def clear_root(self, root: str) -> None:
        self.conn.execute("DELETE FROM entries WHERE root = ?", (root,))
        self.conn.execute("DELETE FROM dirs WHERE root = ?", (root,))

    def get_dir(self, path: str, *, root: str = "") -> DirectoryState | None:
        row = self.conn.execute(
            "SELECT path, parent, mtime_ns, ctime_ns, inode, device FROM dirs WHERE root = ? AND path = ?",
            (root, path),
        ).fetchone()
        if row is None:
            return None
        return DirectoryState(
            str(row[0]),
            None if row[1] is None else str(row[1]),
            int(row[2]),
            int(row[3]),
            int(row[4]),
            int(row[5]),
        )

    def upsert_dir(
        self,
        path: str,
        parent: str | None,
        mtime_ns: int,
        ctime_ns: int,
        inode: int = 0,
        device: int = 0,
        *,
        root: str = "",
    ) -> bool:
        old = self.get_dir(path, root=root)
        new_state = DirectoryState(path, parent, mtime_ns, ctime_ns, inode, device)
        if old == new_state:
            return False
        self.conn.execute(
            """
            INSERT INTO dirs(root, path, parent, mtime_ns, ctime_ns, inode, device)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(root, path) DO UPDATE SET
                parent = excluded.parent,
                mtime_ns = excluded.mtime_ns,
                ctime_ns = excluded.ctime_ns,
                inode = excluded.inode,
                device = excluded.device
            """,
            (root, path, parent, mtime_ns, ctime_ns, inode, device),
        )
        return True

    def get_entry(self, path: str, *, root: str = "") -> CatalogEntry | None:
        row = self.conn.execute(
            "SELECT path, parent, is_dir, size, mtime_ns, ctime_ns "
            "FROM entries WHERE root = ? AND path = ?",
            (root, path),
        ).fetchone()
        if row is None:
            return None
        return CatalogEntry(
            str(row[0]),
            str(row[1]),
            bool(row[2]),
            None if row[3] is None else int(row[3]),
            int(row[4]),
            int(row[5]),
        )

    def upsert_entry(self, entry: CatalogEntry, *, root: str = "") -> bool:
        old = self.get_entry(entry.path, root=root)
        if old == entry:
            return False
        self.conn.execute(
            """
            INSERT INTO entries(root, path, parent, is_dir, size, mtime_ns, ctime_ns)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(root, path) DO UPDATE SET
                parent = excluded.parent,
                is_dir = excluded.is_dir,
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                ctime_ns = excluded.ctime_ns
            """,
            (
                root,
                entry.path,
                entry.parent,
                1 if entry.is_dir else 0,
                entry.size,
                entry.mtime_ns,
                entry.ctime_ns,
            ),
        )
        return True

    def delete_entry(self, path: str, *, root: str = "") -> bool:
        cursor = self.conn.execute(
            "DELETE FROM entries WHERE root = ? AND path = ?",
            (root, path),
        )
        return cursor.rowcount > 0

    def delete_subtree(self, path: str, *, root: str = "") -> list[str]:
        """Delete an entry and all descendants; return removed directory paths."""
        if path == "":
            dirs = [
                str(row[0])
                for row in self.conn.execute(
                    "SELECT path FROM dirs WHERE root = ?",
                    (root,),
                )
            ]
            self.clear_root(root)
            return dirs

        lower = path + "/"
        upper = path + "0"
        subtree = "root = ? AND (path = ? OR (path >= ? AND path < ?))"
        params = (root, path, lower, upper)
        dirs = [
            str(row[0])
            for row in self.conn.execute(
                f"SELECT path FROM dirs WHERE {subtree}",
                params,
            )
        ]
        self.conn.execute(f"DELETE FROM entries WHERE {subtree}", params)
        self.conn.execute(f"DELETE FROM dirs WHERE {subtree}", params)
        return dirs

    def get_entries_by_parent(self, parent: str, *, root: str = "") -> dict[str, CatalogEntry]:
        result: dict[str, CatalogEntry] = {}
        for row in self.conn.execute(
            "SELECT path, parent, is_dir, size, mtime_ns, ctime_ns "
            "FROM entries WHERE root = ? AND parent = ? ORDER BY path",
            (root, parent),
        ):
            entry = CatalogEntry(
                str(row[0]),
                str(row[1]),
                bool(row[2]),
                None if row[3] is None else int(row[3]),
                int(row[4]),
                int(row[5]),
            )
            result[entry.path] = entry
        return result

    def get_child_dirs(self, parent: str, *, root: str = "") -> list[str]:
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT path FROM dirs WHERE root = ? AND parent = ? ORDER BY path",
                (root, parent),
            )
        ]

    def iter_entries(self, *, root: str | None = None) -> Iterator[CatalogEntry]:
        if root is None:
            cursor = self.conn.execute(
                "SELECT path, parent, is_dir, size, mtime_ns, ctime_ns "
                "FROM entries ORDER BY root, path"
            )
        else:
            cursor = self.conn.execute(
                "SELECT path, parent, is_dir, size, mtime_ns, ctime_ns "
                "FROM entries WHERE root = ? ORDER BY path",
                (root,),
            )
        for row in cursor:
            yield CatalogEntry(
                str(row[0]),
                str(row[1]),
                bool(row[2]),
                None if row[3] is None else int(row[3]),
                int(row[4]),
                int(row[5]),
            )

    def iter_dir_paths(self, *, root: str | None = None) -> Iterator[str]:
        if root is None:
            cursor = self.conn.execute("SELECT path FROM dirs ORDER BY root, path")
        else:
            cursor = self.conn.execute(
                "SELECT path FROM dirs WHERE root = ? ORDER BY path",
                (root,),
            )
        for row in cursor:
            yield str(row[0])

    def counts(self, *, root: str | None = None) -> tuple[int, int, int]:
        if root is None:
            entries = int(self.conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
            directories = int(
                self.conn.execute("SELECT COUNT(*) FROM entries WHERE is_dir = 1").fetchone()[0]
            )
        else:
            entries = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM entries WHERE root = ?", (root,)
                ).fetchone()[0]
            )
            directories = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM entries WHERE root = ? AND is_dir = 1",
                    (root,),
                ).fetchone()[0]
            )
        files = entries - directories
        return entries, directories, files
