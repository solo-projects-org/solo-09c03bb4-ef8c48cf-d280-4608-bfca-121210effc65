#!/usr/bin/env python3
"""Storage self-check: derived-state occupancy before vs after sharing steam details.

Builds two databases from the SAME continuous run — all-distinct steam values,
max_lag = 30 — once with the old v1 layout (every sample row embeds its whole
31-value steam window as JSON) and once with the current v2 code (fixed-size
sample rows + shared, reference-counted steam entries).  It then verifies both
layouts produce the identical summary and prints row counts and table/index
bytes (via the dbstat vtab) for each.

    python3 examples/storage_benchmark.py [minutes]   # default 1440
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import service  # noqa: E402
from app.analytics import summarize  # noqa: E402
from app.db import Store  # noqa: E402

MAX_LAG = 30
TRIAL = "bench"
BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
MINUTE_FMT = "%Y-%m-%dT%H:%M:00+00:00"
NOW = "2026-01-02T00:00:00+00:00"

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


def minute_key(offset: int) -> str:
    return (BASE + timedelta(minutes=offset)).strftime(MINUTE_FMT)


def make_readings(minutes: int) -> tuple[list[dict], list[dict]]:
    """Continuous run; every steam value is distinct."""
    steam = [
        {"minute": i, "value": round(50.0 + i * 0.013 + (i % 7) * 0.0007, 6)}
        for i in range(-MAX_LAG, minutes)
    ]
    moisture = [
        {"minute": i, "value": round(5.0 + 0.3 * steam[i + MAX_LAG - 2]["value"]
                                     + 0.01 * (i % 5), 6)}
        for i in range(minutes)
    ]
    return steam, moisture


def build_v1(path: str, minutes: int) -> tuple[int, list]:
    """Old layout: each sample row embeds all L+1 steam values as JSON."""
    steam, moisture = make_readings(minutes)
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.execute("INSERT INTO trials VALUES (?, ?, ?)", (TRIAL, MAX_LAG, NOW))
    for row in steam:
        conn.execute(
            "INSERT INTO readings VALUES (?, 'steam_flow', ?, ?, 0, ?)",
            (TRIAL, minute_key(row["minute"]), row["value"], NOW),
        )
    for row in moisture:
        conn.execute(
            "INSERT INTO readings VALUES (?, 'moisture', ?, ?, 0, ?)",
            (TRIAL, minute_key(row["minute"]), row["value"], NOW),
        )
    steam_by_minute = {row["minute"]: row["value"] for row in steam}
    samples = []
    for row in moisture:
        t = row["minute"]
        window = [steam_by_minute[t - lag] for lag in range(MAX_LAG + 1)]
        samples.append((row["value"], window))
        conn.execute(
            "INSERT INTO sample_points VALUES (?, ?, ?, ?, ?)",
            (TRIAL, minute_key(t), row["value"], json.dumps(window), NOW),
        )
    count, correlations = summarize(samples, MAX_LAG)
    conn.execute(
        "INSERT INTO trial_summary VALUES (?, ?, ?, ?)",
        (TRIAL, count, json.dumps(correlations), NOW),
    )
    conn.commit()
    conn.close()
    return count, correlations


def build_v2(path: str, minutes: int) -> tuple[int, list]:
    """Current layout, written through the real service path."""
    steam, moisture = make_readings(minutes)
    store = Store(path, journal_mode="DELETE")
    try:
        service.create_trial(store, TRIAL, MAX_LAG)
        result = service.apply_readings(
            store,
            TRIAL,
            [
                service.Reading(BASE + timedelta(minutes=row["minute"]),
                                row["value"], False)
                for row in steam
            ],
            [
                service.Reading(BASE + timedelta(minutes=row["minute"]),
                                row["value"], False)
                for row in moisture
            ],
        )
    finally:
        store.close()
    count = result["sample_count"]
    correlations = [c["pearson"] for c in result["correlations"]]
    return count, correlations


def measure(path: str) -> dict:
    """Row counts and per-object bytes (dbstat) after a VACUUM."""
    conn = sqlite3.connect(path)
    conn.execute("VACUUM")
    objects = dict(
        conn.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name").fetchall()
    )
    counts = {}
    for table in ("trials", "trial_summary", "readings", "sample_points",
                  "steam_entries"):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        counts[table] = (
            conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if exists else None
        )
    conn.close()
    return {"counts": counts, "objects": objects, "file_bytes": os.path.getsize(path)}


def table_bytes(measured: dict, table: str) -> tuple[int, int]:
    """(table bytes, index bytes) for one logical table."""
    table_bytes_ = measured["objects"].get(table, 0)
    index_bytes = sum(
        size
        for name, size in measured["objects"].items()
        if name != table
        and (name == f"sqlite_autoindex_{table}_1"
             or (table == "readings" and name == "idx_readings_trial_minute"))
    )
    return table_bytes_, index_bytes


def fmt(value: int | None) -> str:
    return "—" if value is None else f"{value:,}"


def main() -> None:
    minutes = int(sys.argv[1]) if len(sys.argv) > 1 else 1440
    with tempfile.TemporaryDirectory() as tmp:
        v1_path = os.path.join(tmp, "before.db")
        v2_path = os.path.join(tmp, "after.db")
        v1_summary = build_v1(v1_path, minutes)
        v2_summary = build_v2(v2_path, minutes)

        assert v1_summary[0] == v2_summary[0], "sample counts differ"
        assert v1_summary[1] == v2_summary[1], "correlations differ"

        before = measure(v1_path)
        after = measure(v2_path)

    samples = after["counts"]["sample_points"]
    sp_before = table_bytes(before, "sample_points")
    sp_after = table_bytes(after, "sample_points")
    se_after = table_bytes(after, "steam_entries")
    readings_before = table_bytes(before, "readings")
    readings_after = table_bytes(after, "readings")
    derived_before = sum(sp_before)
    derived_after = sum(sp_after) + sum(se_after)

    print(f"连续试车 {minutes} 分钟, max_lag = {MAX_LAG}, 蒸汽值各不相同")
    print(f"摘要一致: 样本数 {v1_summary[0]}, "
          f"{MAX_LAG + 1} 档 Pearson 系数逐个相等\n")
    print(f"{'对象':<34}{'优化前 (v1)':>14}{'优化后 (v2)':>14}")
    print("-" * 62)
    print(f"{'sample_points 行数 (配对记录)':<34}{fmt(samples):>14}{fmt(samples):>14}")
    print(f"{'steam_entries 行数 (共享蒸汽明细)':<34}{fmt(None):>14}"
          f"{fmt(after['counts']['steam_entries']):>14}")
    print(f"{'蒸汽值副本总数':<34}{fmt(samples * (MAX_LAG + 1)):>14}"
          f"{fmt(after['counts']['steam_entries']):>14}")
    print(f"{'sample_points 表字节':<34}{fmt(sp_before[0]):>14}{fmt(sp_after[0]):>14}")
    print(f"{'sample_points 索引字节':<34}{fmt(sp_before[1]):>14}{fmt(sp_after[1]):>14}")
    print(f"{'steam_entries 表字节':<34}{fmt(None):>14}{fmt(se_after[0]):>14}")
    print(f"{'steam_entries 索引字节':<34}{fmt(None):>14}{fmt(se_after[1]):>14}")
    print(f"{'派生态合计字节 (明细+索引)':<34}{fmt(derived_before):>14}"
          f"{fmt(derived_after):>14}")
    print(f"{'readings 表+索引字节 (原始读数)':<34}{fmt(sum(readings_before)):>14}"
          f"{fmt(sum(readings_after)):>14}")
    print(f"{'数据库文件总字节 (VACUUM 后)':<34}{fmt(before['file_bytes']):>14}"
          f"{fmt(after['file_bytes']):>14}")
    ratio = derived_before / derived_after if derived_after else float("inf")
    print(f"\n派生态占用下降 {derived_before - derived_after:,} 字节 "
          f"(优化前是优化后的 {ratio:.1f} 倍)")
    print("自检通过: 两种布局的摘要完全一致")


if __name__ == "__main__":
    main()
