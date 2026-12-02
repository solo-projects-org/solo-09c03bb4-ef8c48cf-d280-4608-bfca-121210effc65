"""SQLite persistence for a single-trial paper-machine analysis.

Tables
------
``trials``
    One row per trial, holding the max lag configured at creation.
``readings``
    The two raw minute series (``steam_flow`` and ``moisture``).  A reading is
    either a value or explicitly missing.  Raw readings are never rewritten by
    derived-state maintenance and survive every correction batch.
``steam_entries``
    Shared steam detail: one row per (trial, minute) holding the steam value
    used by every sample whose lag window covers that minute.  ``refs``
    counts those samples; the row is reclaimed when the last sample using it
    exits.  Overlapping windows therefore share a single copy of a reading
    instead of each storing their own.
``sample_points``
    Fixed-size pairing record: one row per moisture minute with a complete
    lag window, holding only the moisture value.  The steam half of the
    pairing is resolved through ``steam_entries`` (minutes t, t-1, ..., t-L),
    so a sample costs the same space no matter how many lag tiers exist.
``trial_summary``
    The materialized summary: shared sample count and the Pearson coefficient
    per lag.  Analysis queries read only this table.

The summary is rebuilt from the derived tables inside the same transaction
that writes raw readings, so readings, sample details and summary always
become visible together and a failed write rolls everything back.

Schema versioning
-----------------
``PRAGMA user_version`` tracks the layout.  Version 1 stored every sample's
steam window inline as JSON, so one steam reading could be copied into as
many as 31 sample rows.  Opening such a database migrates it to version 2 in
a single transaction: the shared steam entries and fixed-size sample rows are
rebuilt from the old rows, the old table is dropped, and on any failure the
whole upgrade rolls back leaving the v1 data untouched.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from datetime import datetime
from typing import Iterator

SCHEMA_VERSION = 2

_TRIALS_DDL = """
    CREATE TABLE IF NOT EXISTS trials (
        trial_id   TEXT PRIMARY KEY,
        max_lag    INTEGER NOT NULL CHECK (max_lag BETWEEN 1 AND 30),
        created_at TEXT NOT NULL
    )
    """
_SUMMARY_DDL = """
    CREATE TABLE IF NOT EXISTS trial_summary (
        trial_id          TEXT PRIMARY KEY REFERENCES trials(trial_id) ON DELETE CASCADE,
        sample_count      INTEGER NOT NULL,
        correlations_json TEXT NOT NULL,
        updated_at        TEXT NOT NULL
    )
    """
_READINGS_DDL = """
    CREATE TABLE IF NOT EXISTS readings (
        trial_id   TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
        series     TEXT NOT NULL CHECK (series IN ('steam_flow', 'moisture')),
        minute     TEXT NOT NULL,
        value      REAL,
        missing    INTEGER NOT NULL DEFAULT 0 CHECK (missing IN (0, 1)),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (trial_id, series, minute)
    )
    """
_READINGS_INDEX_DDL = """
    CREATE INDEX IF NOT EXISTS idx_readings_trial_minute
        ON readings (trial_id, minute)
    """
_STEAM_ENTRIES_DDL = """
    CREATE TABLE IF NOT EXISTS steam_entries (
        trial_id TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
        minute   INTEGER NOT NULL,
        value    REAL NOT NULL,
        refs     INTEGER NOT NULL CHECK (refs >= 0),
        PRIMARY KEY (trial_id, minute)
    )
    """
_SAMPLE_POINTS_DDL = """
    CREATE TABLE IF NOT EXISTS sample_points (
        trial_id TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
        minute   INTEGER NOT NULL,
        moisture REAL NOT NULL,
        PRIMARY KEY (trial_id, minute)
    )
    """

SCHEMA_STATEMENTS = [
    _TRIALS_DDL,
    _SUMMARY_DDL,
    _READINGS_DDL,
    _READINGS_INDEX_DDL,
    _STEAM_ENTRIES_DDL,
    _SAMPLE_POINTS_DDL,
]

# One upsert per reference: insert the shared copy on first use, afterwards
# only the reference count moves.
_INCREF_SQL = (
    "INSERT INTO steam_entries (trial_id, minute, value, refs) "
    "VALUES (?, ?, ?, 1) "
    "ON CONFLICT (trial_id, minute) DO UPDATE SET refs = refs + 1"
)

SERIES = ("steam_flow", "moisture")
STEAM = "steam_flow"
MOISTURE = "moisture"

# Bound the number of host variables in a single IN (...) lookup.
_IN_CHUNK = 500


def minute_epoch(text: str) -> int:
    """Epoch seconds of a stored raw-reading minute (UTC, minute-aligned)."""
    return int(datetime.fromisoformat(text).timestamp())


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
            try:
                self._init_schema()
            except BaseException:
                self._conn.close()
                raise

    def _init_schema(self) -> None:
        """Create the v2 schema, or upgrade a v1 database in one transaction.

        A failed upgrade rolls back completely: the old tables and every raw
        reading stay exactly as they were.
        """
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version != 0:
            raise RuntimeError(
                f"unsupported schema version {version}; expected 0 or {SCHEMA_VERSION}"
            )
        with self.transaction() as conn:
            is_v1 = conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'sample_points'"
            ).fetchone()
            if is_v1:
                self._migrate_v1_to_v2(conn)
            else:
                for statement in SCHEMA_STATEMENTS:
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _migrate_v1_to_v2(self, conn: sqlite3.Connection) -> None:
        """Replace per-sample steam JSON with shared, reference-counted entries.

        The old ``sample_points`` rows already carry every sample's steam
        window, so the new derived state is rebuilt from them directly; raw
        readings and the summary are not touched.
        """
        conn.execute("ALTER TABLE sample_points RENAME TO sample_points_v1")
        conn.execute(_STEAM_ENTRIES_DDL)
        conn.execute(_SAMPLE_POINTS_DDL)
        rows = conn.execute(
            "SELECT trial_id, minute, moisture, steam_json "
            "FROM sample_points_v1 ORDER BY trial_id, minute"
        ).fetchall()
        entry_batch: list[tuple[str, int, float]] = []
        for row in rows:
            minute = minute_epoch(row["minute"])
            self.insert_sample_point(conn, row["trial_id"], minute, row["moisture"])
            for lag, value in enumerate(json.loads(row["steam_json"])):
                entry_batch.append((row["trial_id"], minute - 60 * lag, value))
            if len(entry_batch) >= 50000:
                conn.executemany(_INCREF_SQL, entry_batch)
                entry_batch.clear()
        if entry_batch:
            conn.executemany(_INCREF_SQL, entry_batch)
        conn.execute("DROP TABLE sample_points_v1")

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

    # -- sample points --------------------------------------------------
    def list_sample_minutes(
        self, conn: sqlite3.Connection, trial_id: str, minutes: list[int]
    ) -> list[int]:
        """Which of the given candidate minutes currently have a sample row."""
        found: list[int] = []
        for i in range(0, len(minutes), _IN_CHUNK):
            chunk = minutes[i : i + _IN_CHUNK]
            marks = ",".join("?" * len(chunk))
            rows = conn.execute(
                "SELECT minute FROM sample_points "
                f"WHERE trial_id = ? AND minute IN ({marks})",
                (trial_id, *chunk),
            ).fetchall()
            found.extend(row["minute"] for row in rows)
        return found

    def delete_sample_points(
        self, conn: sqlite3.Connection, trial_id: str, minutes: list[int]
    ) -> None:
        conn.executemany(
            "DELETE FROM sample_points WHERE trial_id = ? AND minute = ?",
            [(trial_id, minute) for minute in minutes],
        )

    def insert_sample_point(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        minute: int,
        moisture: float,
    ) -> None:
        conn.execute(
            "INSERT INTO sample_points (trial_id, minute, moisture) "
            "VALUES (?, ?, ?)",
            (trial_id, minute, moisture),
        )

    def list_sample_points(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT minute, moisture FROM sample_points "
            "WHERE trial_id = ? ORDER BY minute",
            (trial_id,),
        ).fetchall()

    # -- shared steam entries -------------------------------------------
    def incref_steam_entries(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        entries: list[tuple[int, float]],
    ) -> None:
        """Add one sample reference to each (minute, value) steam detail."""
        conn.executemany(
            _INCREF_SQL, [(trial_id, minute, value) for minute, value in entries]
        )

    def decref_steam_entries(
        self, conn: sqlite3.Connection, trial_id: str, minutes: list[int]
    ) -> None:
        """Drop one sample reference from each steam minute."""
        conn.executemany(
            "UPDATE steam_entries SET refs = refs - 1 "
            "WHERE trial_id = ? AND minute = ?",
            [(trial_id, minute) for minute in minutes],
        )

    def reclaim_steam_entries(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> int:
        """Delete shared copies no sample references any more."""
        cursor = conn.execute(
            "DELETE FROM steam_entries WHERE trial_id = ? AND refs = 0",
            (trial_id,),
        )
        return cursor.rowcount

    def map_steam_entries(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> dict[int, float]:
        rows = conn.execute(
            "SELECT minute, value FROM steam_entries WHERE trial_id = ?",
            (trial_id,),
        ).fetchall()
        return {row["minute"]: row["value"] for row in rows}

    # -- summary ----------------------------------------------------------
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
