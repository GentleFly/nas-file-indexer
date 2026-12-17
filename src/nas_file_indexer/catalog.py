from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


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


def _like_prefix(path: str) -> str:
    escaped = path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "/%"


class Catalog:
    """Persistent filename catalog backed by SQLite."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._create_schema()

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
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dirs (
                    path TEXT PRIMARY KEY,
                    parent TEXT,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS entries (
                    path TEXT PRIMARY KEY,
                    parent TEXT NOT NULL,
                    is_dir INTEGER NOT NULL,
                    size INTEGER,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL
                )
                """
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS entries_parent_idx ON entries(parent)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS dirs_parent_idx ON dirs(parent)"
            )

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        try:
            yield
            self.conn.commit()
        except Exception:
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

    def get_dir(self, path: str) -> DirectoryState | None:
        row = self.conn.execute(
            "SELECT path, parent, mtime_ns, ctime_ns FROM dirs WHERE path = ?",
            (path,),
        ).fetchone()
        if row is None:
            return None
        return DirectoryState(str(row[0]), None if row[1] is None else str(row[1]), int(row[2]), int(row[3]))

    def upsert_dir(
        self,
        path: str,
        parent: str | None,
        mtime_ns: int,
        ctime_ns: int,
    ) -> bool:
        old = self.get_dir(path)
        new_state = DirectoryState(path, parent, mtime_ns, ctime_ns)
        if old == new_state:
            return False
        self.conn.execute(
            """
            INSERT INTO dirs(path, parent, mtime_ns, ctime_ns)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                parent = excluded.parent,
                mtime_ns = excluded.mtime_ns,
                ctime_ns = excluded.ctime_ns
            """,
            (path, parent, mtime_ns, ctime_ns),
        )
        return True

    def get_entry(self, path: str) -> CatalogEntry | None:
        row = self.conn.execute(
            "SELECT path, parent, is_dir, size, mtime_ns, ctime_ns FROM entries WHERE path = ?",
            (path,),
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

    def upsert_entry(self, entry: CatalogEntry) -> bool:
        old = self.get_entry(entry.path)
        if old == entry:
            return False
        self.conn.execute(
            """
            INSERT INTO entries(path, parent, is_dir, size, mtime_ns, ctime_ns)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                parent = excluded.parent,
                is_dir = excluded.is_dir,
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                ctime_ns = excluded.ctime_ns
            """,
            (
                entry.path,
                entry.parent,
                1 if entry.is_dir else 0,
                entry.size,
                entry.mtime_ns,
                entry.ctime_ns,
            ),
        )
        return True

    def delete_entry(self, path: str) -> bool:
        cursor = self.conn.execute("DELETE FROM entries WHERE path = ?", (path,))
        return cursor.rowcount > 0

    def delete_subtree(self, path: str) -> list[str]:
        """Delete an entry and all descendants; return removed directory paths."""
        if path == "":
            dirs = [str(row[0]) for row in self.conn.execute("SELECT path FROM dirs")]
            self.conn.execute("DELETE FROM entries")
            self.conn.execute("DELETE FROM dirs")
            return dirs

        pattern = _like_prefix(path)
        dirs = [
            str(row[0])
            for row in self.conn.execute(
                "SELECT path FROM dirs WHERE path = ? OR path LIKE ? ESCAPE '\\'",
                (path, pattern),
            )
        ]
        self.conn.execute(
            "DELETE FROM entries WHERE path = ? OR path LIKE ? ESCAPE '\\'",
            (path, pattern),
        )
        self.conn.execute(
            "DELETE FROM dirs WHERE path = ? OR path LIKE ? ESCAPE '\\'",
            (path, pattern),
        )
        return dirs

    def get_entries_by_parent(self, parent: str) -> dict[str, CatalogEntry]:
        result: dict[str, CatalogEntry] = {}
        for row in self.conn.execute(
            "SELECT path, parent, is_dir, size, mtime_ns, ctime_ns "
            "FROM entries WHERE parent = ? ORDER BY path",
            (parent,),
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

    def get_child_dirs(self, parent: str) -> list[str]:
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT path FROM dirs WHERE parent = ? ORDER BY path",
                (parent,),
            )
        ]

    def iter_entries(self) -> Iterator[CatalogEntry]:
        for row in self.conn.execute(
            "SELECT path, parent, is_dir, size, mtime_ns, ctime_ns "
            "FROM entries ORDER BY path"
        ):
            yield CatalogEntry(
                str(row[0]),
                str(row[1]),
                bool(row[2]),
                None if row[3] is None else int(row[3]),
                int(row[4]),
                int(row[5]),
            )

    def iter_dir_paths(self) -> Iterator[str]:
        for row in self.conn.execute("SELECT path FROM dirs ORDER BY path"):
            yield str(row[0])

    def counts(self) -> tuple[int, int, int]:
        entries = int(self.conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
        directories = int(
            self.conn.execute("SELECT COUNT(*) FROM entries WHERE is_dir = 1").fetchone()[0]
        )
        files = entries - directories
        return entries, directories, files
