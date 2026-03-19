from __future__ import annotations

import sqlite3
from pathlib import Path


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL UNIQUE,
            source_path TEXT NOT NULL,
            provider_name TEXT NOT NULL,
            auth_mode TEXT,
            account_id TEXT,
            email TEXT,
            plan_type TEXT,
            access_token TEXT NOT NULL,
            refresh_token TEXT,
            expires_at INTEGER,
            imported_at TEXT NOT NULL,
            last_checked_at TEXT,
            last_used_at TEXT,
            last_status TEXT,
            last_error TEXT,
            success_count INTEGER NOT NULL DEFAULT 0,
            failure_count INTEGER NOT NULL DEFAULT 0,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            disabled INTEGER NOT NULL DEFAULT 0,
            disabled_reason TEXT,
            state TEXT NOT NULL DEFAULT 'healthy',
            cooldown_until TEXT,
            state_changed_at TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_tokens_available
        ON tokens(disabled, state, cooldown_until, consecutive_failures, success_count, last_used_at);

        CREATE TABLE IF NOT EXISTS request_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_id INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            path TEXT NOT NULL,
            method TEXT NOT NULL,
            upstream_status INTEGER,
            outcome TEXT NOT NULL,
            detail TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(token_id) REFERENCES tokens(id) ON DELETE CASCADE
        );
        """
    )
    _ensure_column(conn, "tokens", "state", "TEXT NOT NULL DEFAULT 'healthy'")
    _ensure_column(conn, "tokens", "cooldown_until", "TEXT")
    _ensure_column(conn, "tokens", "state_changed_at", "TEXT")
    conn.commit()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column in existing:
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
