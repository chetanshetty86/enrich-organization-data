"""SQLite-backed persistence store for results and caches."""

import json
import sqlite3
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any


class Store:
    """SQLite-backed persistence store for results and caches."""

    def __init__(self, path: str, commit_every: int = 200) -> None:
        """Initialize the store with the given SQLite file path.

        Args:
            path: Path to the SQLite database file.
            commit_every: Number of operations before committing.
        """
        db_path = Path(path)
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()
        self.commit_every = commit_every
        self._pending = 0

    def _init_schema(self) -> None:
        """Create tables if they do not exist."""
        c = self.conn
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS results (
                unique_id TEXT PRIMARY KEY,
                status    TEXT,
                data      TEXT,
                updated   REAL
            )"""
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS cache_geocode (
                key TEXT PRIMARY KEY, value TEXT)"""
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS cache_domain (
                key TEXT PRIMARY KEY, value TEXT)"""
        )
        c.commit()

    # ---- results / checkpoint ----
    def done_ids(self) -> set[str]:
        """Return a set of unique_ids that have been processed."""
        cur = self.conn.execute("SELECT unique_id FROM results")
        return {r[0] for r in cur.fetchall()}

    def save_result(self, unique_id: str, status: str, data: dict) -> None:
        """Save a result row into the results table."""
        self.conn.execute(
            "INSERT OR REPLACE INTO results VALUES (?,?,?,?)",
            (str(unique_id), status, json.dumps(data), time.time()),
        )
        self._pending += 1
        if self._pending >= self.commit_every:
            self.flush()

    def iter_results(self) -> Generator[tuple[str, str, dict], None, None]:
        """Yield all results as tuples of (unique_id, status, data)."""
        cur = self.conn.execute("SELECT unique_id, status, data FROM results")
        for uid, status, data in cur:
            yield uid, status, json.loads(data)

    def result_count(self) -> int:
        """Return the number of results stored."""
        count = self.conn.execute("SELECT COUNT(*) FROM results").fetchone()
        if count is None:
            return 0
        return int(count[0])

    # ---- caches ----
    def cache_get(self, table: str, key: str) -> Any | None:
        """Retrieve a cached value from the specified cache table."""
        row = self.conn.execute(
            f"SELECT value FROM {table} WHERE key=?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def cache_set(self, table: str, key: str, value: Any) -> None:
        """Set a cached value in the specified cache table."""
        self.conn.execute(
            f"INSERT OR REPLACE INTO {table} VALUES (?,?)",
            (key, json.dumps(value)),
        )
        self._pending += 1
        if self._pending >= self.commit_every:
            self.flush()

    def flush(self) -> None:
        """Commit pending transactions to the database."""
        self.conn.commit()
        self._pending = 0

    def close(self) -> None:
        """Flush and close the database connection."""
        self.flush()
        self.conn.close()
