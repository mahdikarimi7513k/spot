from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class BotDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    joined_at TEXT NOT NULL,
                    last_seen TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    input_name TEXT,
                    output_name TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                """
            )
            self._conn.commit()

    def upsert_user(self, user_id: int, username: str | None, first_name: str | None) -> None:
        now = _now()
        with self._lock:
            self._conn.execute(
                """INSERT INTO users(user_id, username, first_name, joined_at, last_seen)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     username=excluded.username,
                     first_name=excluded.first_name,
                     last_seen=excluded.last_seen""",
                (user_id, username, first_name, now, now),
            )
            self._conn.commit()

    def record_conversion(self, user_id: int, mode: str, status: str,
                          input_name: str | None, output_name: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversions(user_id, mode, status, input_name, output_name, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (user_id, mode, status, input_name, output_name, _now()),
            )
            self._conn.commit()

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str | None) -> None:
        with self._lock:
            if value is None:
                self._conn.execute("DELETE FROM settings WHERE key=?", (key,))
            else:
                self._conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
            self._conn.commit()

    def stats(self) -> dict:
        with self._lock:
            users = self._conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
            conv = self._conn.execute(
                "SELECT status, COUNT(*) c FROM conversions GROUP BY status"
            ).fetchall()
            by_status = {r["status"]: r["c"] for r in conv}
            today = self._conn.execute(
                "SELECT COUNT(*) c FROM users WHERE date(joined_at)=date('now')"
            ).fetchone()["c"]
            return {"users": users, "today": today, "conversions": by_status}

    def recent_users(self, limit: int = 15, offset: int = 0) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM users ORDER BY joined_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()

    def all_user_ids(self) -> list[int]:
        with self._lock:
            rows = self._conn.execute("SELECT user_id FROM users").fetchall()
            return [r["user_id"] for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
