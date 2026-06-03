"""SQLite storage layer.

Why SQLite (see CHOICES.md): single-store-per-node analytics with modest write
rates; zero-ops, embedded, transactional, and the UNIQUE(event_id) constraint
gives us idempotent ingest for free via INSERT OR IGNORE. The access pattern is
"append events, aggregate on read", which SQLite handles comfortably for one
store's traffic. Swapping to Postgres is a connection-string change — all access
is funnelled through this module.

Graceful degradation: every public method raises `DBUnavailable` on failure (or
when SI_DB_FORCE_DOWN=1), which the API maps to HTTP 503 with a structured body
and no stack trace.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from .core.config import settings


class DBUnavailable(Exception):
    """Storage is unreachable -> surfaces as HTTP 503."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id     TEXT PRIMARY KEY,
    store_id     TEXT NOT NULL,
    camera_id    TEXT,
    visitor_id   TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    ts           TEXT NOT NULL,          -- ISO-8601 UTC
    ts_epoch     REAL NOT NULL,          -- derived, for fast range queries
    zone_id      TEXT,
    sku_zone     TEXT,
    dwell_ms     INTEGER DEFAULT 0,
    is_staff     INTEGER DEFAULT 0,
    confidence   REAL DEFAULT 1.0,
    queue_depth  INTEGER,
    session_seq  INTEGER,
    ingested_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_store_ts   ON events(store_id, ts_epoch);
CREATE INDEX IF NOT EXISTS ix_events_store_vis  ON events(store_id, visitor_id);
CREATE INDEX IF NOT EXISTS ix_events_store_type ON events(store_id, event_type);
"""


class Database:
    def __init__(self, path: str | None = None):
        self.path = path or settings.db_path
        self._local = threading.local()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._shared_mem_conn: sqlite3.Connection | None = None
        self._init_schema()

    # -- connection management -------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        if settings.force_db_down:
            raise DBUnavailable("database forced down (SI_DB_FORCE_DOWN=1)")
        # An in-memory DB must reuse one connection or it vanishes between calls.
        if self.path == ":memory:":
            if self._shared_mem_conn is None:
                self._shared_mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._shared_mem_conn.row_factory = sqlite3.Row
            return self._shared_mem_conn
        conn = getattr(self._local, "conn", None)
        if conn is None:
            try:
                conn = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA foreign_keys=ON;")
            except sqlite3.Error as exc:
                raise DBUnavailable(str(exc)) from exc
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        try:
            conn = self._connect()
            conn.executescript(SCHEMA)
            conn.commit()
        except DBUnavailable:
            pass  # will surface on first real request

    # -- writes ----------------------------------------------------------------
    def insert_events(self, rows: Iterable[dict]) -> tuple[int, int]:
        """Idempotent batch insert. Returns (stored, duplicates_ignored)."""
        try:
            conn = self._connect()
            cur = conn.cursor()
            before = conn.total_changes
            stored = 0
            rows = list(rows)
            cur.executemany(
                """INSERT OR IGNORE INTO events
                   (event_id, store_id, camera_id, visitor_id, event_type, ts, ts_epoch,
                    zone_id, sku_zone, dwell_ms, is_staff, confidence, queue_depth,
                    session_seq, ingested_at)
                   VALUES (:event_id,:store_id,:camera_id,:visitor_id,:event_type,:ts,:ts_epoch,
                    :zone_id,:sku_zone,:dwell_ms,:is_staff,:confidence,:queue_depth,
                    :session_seq,:ingested_at)""",
                rows,
            )
            conn.commit()
            stored = conn.total_changes - before
            return stored, len(rows) - stored
        except sqlite3.Error as exc:
            raise DBUnavailable(str(exc)) from exc

    # -- reads -----------------------------------------------------------------
    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        try:
            conn = self._connect()
            return conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise DBUnavailable(str(exc)) from exc

    def query_one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def ping(self) -> bool:
        try:
            self._connect().execute("SELECT 1")
            return True
        except DBUnavailable:
            return False


_db: Database | None = None


def get_db() -> Database:
    global _db
    if _db is None:
        _db = Database()
    return _db


def reset_db_for_tests(path: str = ":memory:") -> Database:
    global _db
    _db = Database(path)
    return _db
