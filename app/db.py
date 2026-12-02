"""SQLite persistence for a single-trial paper-machine analysis.

Tables
------
``trials``
    One row per trial, holding the max lag configured at creation.
``readings``
    The two raw minute series (``steam_flow`` and ``moisture``).  A reading is
    either a value or explicitly missing.
``sample_points``
    Derived state: one row per moisture minute that has a complete set of
    pairs (moisture(t) with steam(t-k) for k = 0..max_lag).  The row keeps the
    moisture value and the steam values for every lag.
``trial_summary``
    The materialized summary: shared sample count and the Pearson coefficient
    per lag.  Analysis queries read only this table.

The summary is rebuilt from ``sample_points`` inside the same transaction that
writes raw readings, so readings and summary always become visible together and
a failed write rolls everything back.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS trials (
    trial_id   TEXT PRIMARY KEY,
    max_lag    INTEGER NOT NULL CHECK (max_lag BETWEEN 1 AND 30),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trial_summary (
    trial_id          TEXT PRIMARY KEY REFERENCES trials(trial_id) ON DELETE CASCADE,
    sample_count      INTEGER NOT NULL,
    correlations_json TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
    trial_id   TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    series     TEXT NOT NULL CHECK (series IN ('steam_flow', 'moisture')),
    minute     TEXT NOT NULL,
    value      REAL,
    missing    INTEGER NOT NULL DEFAULT 0 CHECK (missing IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (trial_id, series, minute)
);

CREATE INDEX IF NOT EXISTS idx_readings_trial_minute
    ON readings (trial_id, minute);

CREATE TABLE IF NOT EXISTS sample_points (
    trial_id   TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    minute     TEXT NOT NULL,
    moisture   REAL NOT NULL,
    steam_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (trial_id, minute)
);
"""

SERIES = ("steam_flow", "moisture")
STEAM = "steam_flow"
MOISTURE = "moisture"


class Store:
    """Small SQLite wrapper shared by the FastAPI process.

    FastAPI runs sync endpoints in a thread pool, so a single connection is
    guarded by an RLock.  ``transaction()`` uses ``BEGIN IMMEDIATE`` to make a
    write atomic; ``snapshot()`` gives consistent reads for the analysis query.
    """

    def __init__(self, path: str, *, journal_mode: str = "WAL") -> None:
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None, timeout=30
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(f"PRAGMA journal_mode={journal_mode}")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextlib.contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    # -- trials ---------------------------------------------------------
    def insert_trial(
        self, conn: sqlite3.Connection, trial_id: str, max_lag: int, now: str
    ) -> None:
        conn.execute(
            "INSERT INTO trials (trial_id, max_lag, created_at) VALUES (?, ?, ?)",
            (trial_id, max_lag, now),
        )
        conn.execute(
            "INSERT INTO trial_summary "
            "(trial_id, sample_count, correlations_json, updated_at) "
            "VALUES (?, 0, ?, ?)",
            (trial_id, json.dumps([None] * (max_lag + 1)), now),
        )

    def fetch_trial(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT trial_id, max_lag, created_at FROM trials WHERE trial_id = ?",
            (trial_id,),
        ).fetchone()

    def fetch_summary(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT sample_count, correlations_json, updated_at "
            "FROM trial_summary WHERE trial_id = ?",
            (trial_id,),
        ).fetchone()

    # -- raw readings ---------------------------------------------------
    def upsert_reading(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        series: str,
        minute: str,
        value: float | None,
        missing: bool,
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO readings "
            "(trial_id, series, minute, value, missing, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (trial_id, series, minute) DO UPDATE SET "
            "value = excluded.value, missing = excluded.missing, "
            "updated_at = excluded.updated_at",
            (trial_id, series, minute, value, 1 if missing else 0, now),
        )

    def read_raw_window(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        start: str,
        end: str,
    ) -> dict[str, dict[str, float | None]]:
        """Return raw records in [start, end] only (inclusive).

        Missing records are mapped to ``None``; a minute that has no row at all
        is simply absent from the dict.  This is the only place that reads the
        raw ``readings`` table during mutations.
        """
        rows = conn.execute(
            "SELECT series, minute, value, missing FROM readings "
            "WHERE trial_id = ? AND minute BETWEEN ? AND ?",
            (trial_id, start, end),
        ).fetchall()
        out: dict[str, dict[str, float | None]] = {"steam_flow": {}, "moisture": {}}
        for row in rows:
            out[row["series"]][row["minute"]] = (
                None if row["missing"] else row["value"]
            )
        return out

    # -- sample points / summary ---------------------------------------
    def delete_sample_points(
        self, conn: sqlite3.Connection, trial_id: str, minutes: list[str]
    ) -> None:
        conn.executemany(
            "DELETE FROM sample_points WHERE trial_id = ? AND minute = ?",
            [(trial_id, minute) for minute in minutes],
        )

    def insert_sample_point(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        minute: str,
        moisture: float,
        steam_values: list[float],
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO sample_points "
            "(trial_id, minute, moisture, steam_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (trial_id, minute, moisture, json.dumps(steam_values), now),
        )

    def list_sample_points(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT minute, moisture, steam_json FROM sample_points "
            "WHERE trial_id = ? ORDER BY minute",
            (trial_id,),
        ).fetchall()

    def update_summary(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        sample_count: int,
        correlations: list[float | None],
        now: str,
    ) -> None:
        conn.execute(
            "UPDATE trial_summary SET sample_count = ?, correlations_json = ?, "
            "updated_at = ? WHERE trial_id = ?",
            (sample_count, json.dumps(correlations), now, trial_id),
        )
