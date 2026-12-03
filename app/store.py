"""SQLite: audit log of every write and decision, plus a tiny key/value store."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,           -- UTC ISO-8601
    kind     TEXT NOT NULL,           -- write | dry-write | blocked | decision | suggestion | error | info
    register INTEGER,
    value    INTEGER,
    ok       INTEGER,
    message  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Kinds that count against the daily write budget. Dry-run writes count too, so a
# dry run is a faithful rehearsal of what the real thing would do.
BUDGET_KINDS = ("write", "dry-write")


class Store:
    def __init__(self, path: Path | str):
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def log(self, kind: str, message: str, register: int | None = None,
            value: int | None = None, ok: bool | None = None,
            ts: datetime | None = None) -> None:
        ts = (ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            self._db.execute(
                "INSERT INTO audit (ts, kind, register, value, ok, message) VALUES (?,?,?,?,?,?)",
                (ts.isoformat(timespec="seconds"), kind, register, value,
                 None if ok is None else int(ok), message),
            )
            self._db.commit()

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, kind, register, value, ok, message FROM audit ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def writes_since(self, since: datetime) -> int:
        with self._lock:
            row = self._db.execute(
                f"SELECT COUNT(*) FROM audit WHERE kind IN ({','.join('?' * len(BUDGET_KINDS))}) "
                "AND ts >= ?",
                (*BUDGET_KINDS, since.astimezone(timezone.utc).isoformat(timespec="seconds")),
            ).fetchone()
        return int(row[0])

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return default if row is None else json.loads(row[0])

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            if value is None:
                self._db.execute("DELETE FROM kv WHERE key = ?", (key,))
            else:
                self._db.execute(
                    "INSERT INTO kv (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value)),
                )
            self._db.commit()
