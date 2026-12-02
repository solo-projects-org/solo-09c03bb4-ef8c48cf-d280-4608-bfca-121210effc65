"""Storage-layout tests: shared steam entries, reference counting, reclaim,
and the v1 -> v2 on-open migration of old SQLite data volumes."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.analytics import summarize
from app.db import SCHEMA_VERSION, Store
from app.main import create_app

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
MINUTE_FMT = "%Y-%m-%dT%H:%M:00+00:00"

# The v1 layout exactly as the pre-optimization code created it.
V1_SCHEMA = """
CREATE TABLE trials (
    trial_id   TEXT PRIMARY KEY,
    max_lag    INTEGER NOT NULL CHECK (max_lag BETWEEN 1 AND 30),
    created_at TEXT NOT NULL
);
CREATE TABLE trial_summary (
    trial_id          TEXT PRIMARY KEY REFERENCES trials(trial_id) ON DELETE CASCADE,
    sample_count      INTEGER NOT NULL,
    correlations_json TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE TABLE readings (
    trial_id   TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    series     TEXT NOT NULL CHECK (series IN ('steam_flow', 'moisture')),
    minute     TEXT NOT NULL,
    value      REAL,
    missing    INTEGER NOT NULL DEFAULT 0 CHECK (missing IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (trial_id, series, minute)
);
CREATE INDEX idx_readings_trial_minute ON readings (trial_id, minute);
CREATE TABLE sample_points (
    trial_id   TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    minute     TEXT NOT NULL,
    moisture   REAL NOT NULL,
    steam_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (trial_id, minute)
);
"""


def minute(offset: int) -> str:
    return (BASE + timedelta(minutes=offset)).strftime(MINUTE_FMT)


def epoch(offset: int) -> int:
    return int((BASE + timedelta(minutes=offset)).timestamp())


def reading(offset: int, value: float | None = None, missing: bool = False) -> dict:
    payload: dict = {"minute": minute(offset), "missing": missing}
    if value is not None:
        payload["value"] = value
    return payload


def make_trial(client, max_lag=2, trial_id="run-1"):
    response = client.post(
        "/trials", json={"trial_id": trial_id, "max_lag": max_lag}
    )
    assert response.status_code == 201, response.text


def steam_rows(store: Store, trial_id: str = "run-1") -> dict[int, tuple[float, int]]:
    with store.snapshot() as conn:
        rows = conn.execute(
            "SELECT minute, value, refs FROM steam_entries WHERE trial_id = ?",
            (trial_id,),
        ).fetchall()
    return {row["minute"]: (row["value"], row["refs"]) for row in rows}


def sample_minutes(store: Store, trial_id: str = "run-1") -> list[int]:
    with store.snapshot() as conn:
        rows = conn.execute(
            "SELECT minute FROM sample_points WHERE trial_id = ? ORDER BY minute",
            (trial_id,),
        ).fetchall()
    return [row["minute"] for row in rows]


# ---------------------------------------------------------------------------
# shared steam details and fixed-size pairing records
# ---------------------------------------------------------------------------


def test_continuous_run_stores_each_steam_reading_once(client, store):
    """L=30 continuous run: every steam minute is one shared row, and the
    interior minutes are referenced by exactly 31 samples (not stored 31 times)."""
    make_trial(client, max_lag=30)
    count = 120
    steam = [reading(i, 50.0 + i * 0.013) for i in range(-30, count)]
    moisture = [reading(i, 5.0 + 0.01 * i) for i in range(0, count)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )

    entries = steam_rows(store)
    assert sample_minutes(store) == [epoch(i) for i in range(count)]
    # One row per distinct steam minute, nothing more.
    assert sorted(entries) == [epoch(i) for i in range(-30, count)]
    refs = [entry_refs for _, entry_refs in entries.values()]
    # Interior minutes serve L+1 samples; edges ramp up/down.  No minute is
    # ever stored more than L+1 references, and every reference is accounted for.
    assert max(refs) == 31
    assert sum(refs) == count * 31
    interior = [refs for m, (_, refs) in entries.items() if epoch(0) <= m <= epoch(89)]
    assert interior == [31] * 90


def test_sample_point_record_is_fixed_size(client, store):
    """The pairing record holds no per-lag data, whatever the lag tier count."""
    make_trial(client, max_lag=30)
    client.put(
        "/trials/run-1/readings",
        json={
            "steam_flow": [reading(i, 1.0 + i) for i in range(-30, 3)],
            "moisture": [reading(i, 2.0 + i) for i in range(0, 3)],
        },
    )
    with store.snapshot() as conn:
        columns = [
            row["name"]
            for row in conn.execute("PRAGMA table_info(sample_points)").fetchall()
        ]
    assert columns == ["trial_id", "minute", "moisture"]


def test_shared_entry_value_tracks_correction(client, store):
    """Correcting a steam reading updates the single shared copy; every sample
    that pairs with it sees the new value (checked via the summary)."""
    make_trial(client, max_lag=1)
    steam = [reading(i, float(i + 1)) for i in range(-1, 8)]
    moisture = [reading(i, float(i + 1)) for i in range(0, 8)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    before = client.get("/trials/run-1/analysis").json()

    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": [reading(4, 500.0)]},
    )
    entries = steam_rows(store)
    assert entries[epoch(4)] == (500.0, 2)  # one copy, referenced by 2 samples
    after = client.get("/trials/run-1/analysis").json()
    assert after["correlations"] != before["correlations"]


# ---------------------------------------------------------------------------
# reference counting and reclaim
# ---------------------------------------------------------------------------


def test_marked_missing_reclaims_steam_detail_but_keeps_raw(client, store):
    make_trial(client, max_lag=2)
    steam = [reading(i, 10.0 + i) for i in range(-2, 5)]
    moisture = [reading(i, 3.0 + i) for i in range(0, 5)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    assert sorted(steam_rows(store)) == [epoch(i) for i in range(-2, 5)]

    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": [reading(2, missing=True)]},
    )
    # Samples 2, 3, 4 needed steam(2); they are gone and so is the shared copy.
    assert sample_minutes(store) == [epoch(0), epoch(1)]
    assert sorted(steam_rows(store)) == [epoch(i) for i in range(-2, 2)]
    # The raw reading stays, marked missing.
    with store.snapshot() as conn:
        row = conn.execute(
            "SELECT missing, value FROM readings WHERE trial_id = 'run-1' "
            "AND series = 'steam_flow' AND minute = ?",
            (minute(2),),
        ).fetchone()
    assert row["missing"] == 1 and row["value"] is None

    # Backfill: the detail is recreated and the samples return.
    response = client.put(
        "/trials/run-1/readings",
        json={"steam_flow": [reading(2, 12.0)]},
    )
    assert response.json()["sample_count"] == 5
    assert sorted(steam_rows(store)) == [epoch(i) for i in range(-2, 5)]
    assert steam_rows(store)[epoch(2)] == (12.0, 3)


def test_detail_kept_while_any_sample_uses_it(client, store):
    """A steam minute loses its detail only when its LAST sample exits."""
    make_trial(client, max_lag=2)
    steam = [reading(i, 10.0 + i) for i in range(-2, 5)]
    moisture = [reading(i, 3.0 + i) for i in range(0, 5)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    # Drop sample 2 only: steam(2) is still used by samples 3 and 4.
    client.put(
        "/trials/run-1/readings",
        json={"moisture": [reading(2, missing=True)]},
    )
    entries = steam_rows(store)
    assert entries[epoch(2)][1] == 2  # refs: samples 3 and 4
    # Drop the rest of steam(2)'s window: now the copy detail must be reclaimed.
    client.put(
        "/trials/run-1/readings",
        json={"moisture": [reading(3, missing=True), reading(4, missing=True)]},
    )
    entries = steam_rows(store)
    assert epoch(2) not in entries
    assert sorted(entries) == [epoch(-2), epoch(-1), epoch(0), epoch(1)]


def test_no_zero_ref_entries_left_behind(client, store):
    make_trial(client, max_lag=3)
    steam = [reading(i, 1.0 + i * 0.5) for i in range(-3, 20)]
    moisture = [reading(i, 2.0 + i) for i in range(0, 20)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    # A batch of edits, marks and backfills, then check the invariant.
    client.put(
        "/trials/run-1/readings",
        json={
            "steam_flow": [reading(5, missing=True), reading(6, 99.0)],
            "moisture": [reading(10, missing=True), reading(11, 42.0)],
        },
    )
    with store.snapshot() as conn:
        orphans = conn.execute(
            "SELECT count(*) AS c FROM steam_entries "
            "WHERE trial_id = 'run-1' AND refs = 0"
        ).fetchone()["c"]
        # refs always equals the number of stored samples whose window covers
        # the minute (recomputed independently here).
        samples = [
            row["minute"]
            for row in conn.execute(
                "SELECT minute FROM sample_points WHERE trial_id = 'run-1'"
            ).fetchall()
        ]
        expected: dict[int, int] = {}
        for sample_minute in samples:
            for lag in range(4):
                key = sample_minute - 60 * lag
                expected[key] = expected.get(key, 0) + 1
        actual = {
            row["minute"]: row["refs"]
            for row in conn.execute(
                "SELECT minute, refs FROM steam_entries WHERE trial_id = 'run-1'"
            ).fetchall()
        }
    assert orphans == 0
    assert actual == expected


# ---------------------------------------------------------------------------
# v1 -> v2 migration
# ---------------------------------------------------------------------------


def build_v1_db(path: str, max_lag: int = 2) -> dict:
    """Create an old-layout database with a continuous run, the v1 way."""
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    now = "2026-01-01T01:00:00+00:00"
    conn.execute(
        "INSERT INTO trials (trial_id, max_lag, created_at) VALUES ('run-1', ?,?)",
        (max_lag, now),
    )
    steam = {i: 10.0 + i * 0.7 for i in range(-max_lag, 40)}
    moisture = {i: 3.0 + i * 1.1 for i in range(0, 40)}
    for i, value in steam.items():
        conn.execute(
            "INSERT INTO readings VALUES ('run-1', 'steam_flow', ?, ?, 0, ?)",
            (minute(i), value, now),
        )
    for i, value in moisture.items():
        conn.execute(
            "INSERT INTO readings VALUES ('run-1', 'moisture', ?, ?, 0, ?)",
            (minute(i), value, now),
        )
    samples = []
    for t in range(0, 40):
        window = [steam[t - lag] for lag in range(max_lag + 1)]
        samples.append((moisture[t], window))
        conn.execute(
            "INSERT INTO sample_points VALUES ('run-1', ?, ?, ?, ?)",
            (minute(t), moisture[t], json.dumps(window), now),
        )
    count, correlations = summarize(samples, max_lag)
    conn.execute(
        "INSERT INTO trial_summary VALUES ('run-1', ?, ?, ?)",
        (count, json.dumps(correlations), now),
    )
    conn.commit()
    conn.close()
    return {"count": count, "correlations": correlations, "steam": steam,
            "moisture": moisture}


def test_v1_database_is_upgraded_in_place(tmp_path):
    path = str(tmp_path / "trial.db")
    expected = build_v1_db(path, max_lag=2)

    store = Store(path)
    try:
        with store.snapshot() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            assert version == SCHEMA_VERSION
            # Old inline-JSON table is gone; raw readings are untouched.
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            assert "sample_points_v1" not in tables
            assert {
                "trials",
                "trial_summary",
                "readings",
                "sample_points",
                "steam_entries",
            } <= tables
            raw_count = conn.execute(
                "SELECT count(*) AS c FROM readings WHERE trial_id = 'run-1'"
            ).fetchone()["c"]
            summary = conn.execute(
                "SELECT sample_count, correlations_json FROM trial_summary "
                "WHERE trial_id = 'run-1'"
            ).fetchone()
        assert raw_count == 40 + 42  # 40 moisture + 42 steam minutes
        assert summary["sample_count"] == expected["count"]
        assert json.loads(summary["correlations_json"]) == expected["correlations"]

        # Derived state: fixed-size samples and one shared entry per steam minute.
        assert sample_minutes(store) == [epoch(i) for i in range(40)]
        entries = steam_rows(store)
        assert sorted(entries) == [epoch(i) for i in range(-2, 40)]
        for i in range(-2, 40):
            value, refs = entries[epoch(i)]
            assert value == pytest.approx(expected["steam"][i])
            lo = max(0, i)
            hi = min(39, i + 2)
            assert refs == hi - lo + 1
    finally:
        store.close()

    # The migrated database serves the analysis endpoint directly.
    store = Store(path)
    try:
        with TestClient(create_app(store)) as client:
            body = client.get("/trials/run-1/analysis").json()
        assert body["sample_count"] == expected["count"]
        assert [c["pearson"] for c in body["correlations"]] == pytest.approx(
            expected["correlations"]
        )
    finally:
        store.close()


def test_failed_migration_keeps_v1_data(tmp_path, monkeypatch):
    path = str(tmp_path / "trial.db")
    expected = build_v1_db(path, max_lag=2)

    def boom(self, conn):
        raise RuntimeError("upgrade blew up")

    monkeypatch.setattr(Store, "_migrate_v1_to_v2", boom)
    with pytest.raises(RuntimeError, match="upgrade blew up"):
        Store(path)
    monkeypatch.undo()

    # Everything is exactly as before the failed upgrade.
    conn = sqlite3.connect(path)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    columns = [row[1] for row in conn.execute("PRAGMA table_info(sample_points)")]
    sample_count = conn.execute("SELECT count(*) FROM sample_points").fetchone()[0]
    summary = conn.execute(
        "SELECT sample_count, correlations_json FROM trial_summary"
    ).fetchone()
    conn.close()
    assert version == 0
    assert "steam_json" in columns
    assert sample_count == 40
    assert summary[0] == expected["count"]
    assert json.loads(summary[1]) == expected["correlations"]

    # And a later open retries the upgrade cleanly.
    store = Store(path)
    try:
        with store.snapshot() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        assert version == SCHEMA_VERSION
        assert len(steam_rows(store)) == 42
    finally:
        store.close()
