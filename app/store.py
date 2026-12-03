"""SQLite: audit log of every write and decision, plus a tiny key/value store."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo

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
-- running mean of measured power per UTC hour (W averaged over the hour ≈ Wh)
CREATE TABLE IF NOT EXISTS energy_hour (
    hour   TEXT PRIMARY KEY,          -- UTC hour start, ISO-8601
    load_w REAL NOT NULL,
    pv_w   REAL NOT NULL,
    n      INTEGER NOT NULL
);
"""

# An hour needs this many samples (≈ minutes at the default 60 s tick) to count.
MIN_SAMPLES = 10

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

    # --- measured energy ------------------------------------------------------
    def add_sample(self, ts: datetime, load_w: float, pv_w: float) -> None:
        hour = ts.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        with self._lock:
            self._db.execute(
                "INSERT INTO energy_hour (hour, load_w, pv_w, n) VALUES (?, ?, ?, 1) "
                "ON CONFLICT(hour) DO UPDATE SET "
                "load_w = (load_w * n + excluded.load_w) / (n + 1), "
                "pv_w = (pv_w * n + excluded.pv_w) / (n + 1), n = n + 1",
                (hour.isoformat(), float(load_w), float(pv_w)),
            )
            self._db.commit()

    def energy_hours(self, since: datetime, until: datetime | None = None) -> dict[datetime, tuple[float, float]]:
        """{UTC hour start: (load kWh, pv kWh)} for hours with enough samples."""
        until = until or datetime.now(timezone.utc) + timedelta(days=1)
        with self._lock:
            rows = self._db.execute(
                "SELECT hour, load_w, pv_w FROM energy_hour WHERE hour >= ? AND hour < ? AND n >= ?",
                (since.astimezone(timezone.utc).isoformat(), until.astimezone(timezone.utc).isoformat(),
                 MIN_SAMPLES),
            ).fetchall()
        return {datetime.fromisoformat(r["hour"]): (r["load_w"] / 1000.0, r["pv_w"] / 1000.0) for r in rows}

    def profile(self, tz: ZoneInfo, now: datetime, days: int = 14, min_days: int = 3
                ) -> tuple[dict[int, float], dict[int, float], int]:
        """Median load and PV (kWh) per local hour of day over the last `days` days.

        The median ignores the odd night with car charging or a day with guests. An hour
        of day is only included once it has `min_days` days of data. Returns
        (load profile, pv profile, number of days with any data).
        """
        hours = self.energy_hours(now - timedelta(days=days), now.replace(minute=0, second=0,
                                                                          microsecond=0))
        loads: dict[int, list[float]] = {}
        pvs: dict[int, list[float]] = {}
        dates = set()
        for start, (load, pv) in hours.items():
            local = start.astimezone(tz)
            dates.add(local.date())
            loads.setdefault(local.hour, []).append(load)
            pvs.setdefault(local.hour, []).append(pv)
        load_p = {h: median(v) for h, v in loads.items() if len(v) >= min_days}
        pv_p = {h: median(v) for h, v in pvs.items() if len(v) >= min_days}
        return load_p, pv_p, len(dates)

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
