"""Durable SQLite record of what has been imported and what was attempted.

An intent is committed BEFORE every remote write and closed in the same commit
that stores its result. An intent still open at startup means the outcome of a
write is unknown, so imports refuse to continue until the user has looked.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable
import uuid

from . import safety
from .errors import AmbiguousWrite, SafeError


FILENAME = "import.sqlite3"
# Photos in these states are never looked at again.
FINAL = ("complete", "existing_duplicate", "skipped_trashed", "skipped_no_date",
         "skipped_unsupported")


class Journal:
    def __init__(self, state: Path):
        path = safety.create_private_dir(state) / FILENAME
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        except FileExistsError:
            pass
        safety._regular_info(path.lstat(), private_secret=True)
        self.db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS albums (source TEXT PRIMARY KEY, name TEXT, remote TEXT);
          CREATE TABLE IF NOT EXISTS assets (source TEXT PRIMARY KEY, album TEXT, status TEXT, remote TEXT);
          CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, kind TEXT, source TEXT,
            status TEXT, remote TEXT, created TEXT);
        """)
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 1:
            # Older releases rejected JPEGs with data after the image. Look at
            # what they skipped once more.
            with self.db:
                self.db.execute("UPDATE assets SET status='new' WHERE status='skipped_unsupported'")
                self.db.execute("PRAGMA user_version=1")

    def close(self) -> None:
        self.db.close()

    def uncertain(self) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT operations.kind, operations.created, "
            "coalesce(albums.name, (SELECT name FROM albums WHERE source=assets.album)), assets.remote "
            "FROM operations LEFT JOIN albums ON albums.source=operations.source "
            "LEFT JOIN assets ON assets.source=operations.source WHERE operations.status='intent'")
        return [dict(zip(("operation", "started", "album", "immich_asset"), row)) for row in rows]

    def ensure_clear(self) -> None:
        if self.uncertain():
            raise SafeError("uncertain_write_needs_review: run 'status', then 'resolve'")

    def abandon_uncertain(self, *, new_album: bool = False) -> int:
        """Close open intents, optionally forgetting the Immich album they used.

        Forgetting is for albums deleted in Immich: the next import creates a
        new one instead of failing on the old id for ever.
        """
        with self.db:
            if new_album:
                forgotten = self.db.execute(
                    "UPDATE albums SET remote=NULL WHERE source IN (SELECT assets.album FROM operations "
                    "JOIN assets ON assets.source=operations.source "
                    "WHERE operations.kind='associate' AND operations.status='intent')").rowcount
                if not forgotten:
                    raise SafeError("no_uncertain_associate_operation_so_no_album_was_forgotten")
            return self.db.execute(
                "UPDATE operations SET status='abandoned' WHERE status='intent'").rowcount

    def album(self, source: str, name: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO albums VALUES (?,?,NULL) "
                            "ON CONFLICT(source) DO UPDATE SET name=excluded.name", (source, name))

    def remote_album(self, source: str) -> str | None:
        return self.db.execute("SELECT remote FROM albums WHERE source=?", (source,)).fetchone()[0]

    def asset(self, key: str) -> tuple[str, str | None] | None:
        return self.db.execute("SELECT status,remote FROM assets WHERE source=?", (key,)).fetchone()

    def add_asset(self, key: str, album: str) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO assets VALUES (?,?,'new',NULL)", (key, album))

    def set_asset(self, key: str, status: str, remote: str | None = None) -> None:
        with self.db:
            self.db.execute("UPDATE assets SET status=?,remote=? WHERE source=?", (status, remote, key))

    def uploaded_by_us(self, key: str, remote: str) -> bool:
        """Is this Immich asset ours, rather than something the user already had?

        True if another imported album produced it, or if an earlier upload of
        this same photo had an unknown outcome: the duplicate check just before
        that upload had confirmed that Immich did not have it.
        """
        return self.db.execute(
            "SELECT 1 FROM assets WHERE remote=? AND status IN ('uploaded','complete') UNION ALL "
            "SELECT 1 FROM operations WHERE source=? AND kind='upload' AND status='abandoned'",
            (remote, key)).fetchone() is not None

    def write(self, kind: str, source: str, action: Callable[[], dict[str, str]]) -> dict[str, str]:
        operation = str(uuid.uuid4())
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.db:
            self.db.execute("INSERT INTO operations VALUES (?,?,?,'intent',NULL,?)",
                            (operation, kind, source, created))
        try:
            result = action()
        except AmbiguousWrite:
            raise
        except SafeError:
            # The client guarantees that nothing was sent.
            with self.db:
                self.db.execute("UPDATE operations SET status='not_sent' WHERE id=?", (operation,))
            raise
        remote = result["id"]
        with self.db:
            self.db.execute("UPDATE operations SET status='succeeded',remote=? WHERE id=?",
                            (remote, operation))
            if kind == "create_album":
                self.db.execute("UPDATE albums SET remote=? WHERE source=?", (remote, source))
            elif kind == "upload":
                status = "uploaded" if result["status"] == "created" else "existing_duplicate"
                self.db.execute("UPDATE assets SET status=?,remote=? WHERE source=?", (status, remote, source))
            elif kind == "associate":
                self.db.execute("UPDATE assets SET status='complete' WHERE source=?", (source,))
        return result

    def summary(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT status,count(*) FROM assets GROUP BY status ORDER BY status"))
