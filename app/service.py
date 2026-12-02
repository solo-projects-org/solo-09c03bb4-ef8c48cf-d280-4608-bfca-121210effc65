"""Trial analysis business logic.

Pairing rule
------------
For a trial with maximum lag ``L`` (1..30 minutes), a moisture reading at minute
``t`` is usable only when steam-flow readings exist for every minute
``t, t-1, ..., t-L``.  The sample is the tuple

    (moisture[t], steam[t], steam[t-1], ..., steam[t-L])

so every lag uses exactly the same set of moisture minutes: the shared sample
count.  A reading that is marked missing counts as absent, exactly like a
minute with no record.

Derived-state layout
--------------------
A sample is stored as a fixed-size ``sample_points`` row (moisture minute +
value); its steam window lives in ``steam_entries``, one shared row per steam
minute with a reference count of the samples using it.  Overlapping windows of
a continuous run therefore keep a single copy of each steam reading instead of
up to L+1.  When a sample leaves, its window's reference counts drop and any
entry nobody uses is reclaimed; the raw reading itself is never touched.

Mutation rule
-------------
Backfill, value change and mark-as-missing all go through ``apply_readings``
and are applied as one batch.  For every mutated minute ``t`` only the raw
records in ``[t - 1h, t + 1h]`` are re-read (merged across the batch).  A steam
reading at ``t`` can affect sample minutes ``t..t+L``; a moisture reading only
affects its own minute.  With ``L <= 30`` every raw minute those candidates
need lies inside the one-hour neighbourhood, so no wider raw scan is required.
Only those candidate samples and their steam entries are adjusted, sampling
uses the batch's freshly written readings, and the summary is recomputed from
the derived tables.  All of this happens in one transaction: if anything
fails, the previous readings, sample details and summary stay in force.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from .analytics import summarize
from .db import MOISTURE, SERIES, STEAM, Store, minute_epoch

MINUTE_FMT = "%Y-%m-%dT%H:%M:00+00:00"
NEIGHBOURHOOD = timedelta(hours=1)
SECONDS_PER_MINUTE = 60


class TrialNotFound(Exception):
    pass


class TrialExists(Exception):
    pass


@dataclass(frozen=True)
class Reading:
    minute: datetime  # UTC, minute-aligned
    value: float | None
    missing: bool

    def __post_init__(self) -> None:
        minute = self.minute
        if minute.tzinfo is None:
            minute = minute.replace(tzinfo=timezone.utc)
        minute = minute.astimezone(timezone.utc)
        if minute.second or minute.microsecond:
            raise ValueError("minute must be aligned to the minute")
        object.__setattr__(self, "minute", minute)

    @property
    def key(self) -> str:
        return format_minute(self.minute)


def format_minute(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(MINUTE_FMT)


def _now() -> str:
    return datetime.now(timezone.utc).strftime(MINUTE_FMT)


def create_trial(store: Store, trial_id: str, max_lag: int) -> dict[str, Any]:
    now = _now()
    with store.transaction() as conn:
        if store.fetch_trial(conn, trial_id) is not None:
            raise TrialExists(trial_id)
        store.insert_trial(conn, trial_id, max_lag, now)
    return {"trial_id": trial_id, "max_lag": max_lag, "created_at": now}


def get_trial(store: Store, trial_id: str) -> dict[str, Any]:
    with store.snapshot() as conn:
        row = store.fetch_trial(conn, trial_id)
    if row is None:
        raise TrialNotFound(trial_id)
    return {"trial_id": row["trial_id"], "max_lag": row["max_lag"],
            "created_at": row["created_at"]}


def _merge_windows(minutes: Iterable[datetime]) -> list[tuple[datetime, datetime]]:
    """Union of [minute - 1h, minute + 1h] neighbourhoods, merged."""
    intervals = sorted(
        (minute - NEIGHBOURHOOD, minute + NEIGHBOURHOOD) for minute in minutes
    )
    merged: list[list[datetime]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + timedelta(minutes=1):
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _read_neighbourhood_raw(
    store: Store,
    conn,
    trial_id: str,
    minutes: set[datetime],
) -> dict[str, dict[int, float | None]]:
    """Raw records around the mutated minutes, keyed by minute epoch."""
    raw: dict[str, dict[int, float | None]] = {STEAM: {}, MOISTURE: {}}
    for start, end in _merge_windows(minutes):
        chunk = store.read_raw_window(
            conn, trial_id, format_minute(start), format_minute(end)
        )
        for series in SERIES:
            for key, value in chunk[series].items():
                raw[series][minute_epoch(key)] = value
    return raw


def _candidate_sample_minutes(
    mutations: dict[str, set[datetime]], max_lag: int
) -> set[int]:
    """Sample minutes (epoch seconds) whose completeness may have changed."""
    candidates: set[int] = set()
    for minute in mutations[MOISTURE]:
        candidates.add(int(minute.timestamp()))
    for minute in mutations[STEAM]:
        base = int(minute.timestamp())
        for offset in range(max_lag + 1):
            candidates.add(base + SECONDS_PER_MINUTE * offset)
    return candidates


def _lag_window(minute: int, max_lag: int) -> list[int]:
    """Steam minute epochs a sample at ``minute`` pairs with."""
    return [minute - SECONDS_PER_MINUTE * lag for lag in range(max_lag + 1)]


def _rebuild_sample_points(
    store: Store,
    conn,
    trial_id: str,
    raw: dict[str, dict[int, float | None]],
    candidates: set[int],
    max_lag: int,
) -> None:
    """Refresh the derived state for the candidate sample minutes only.

    Samples that leave release their steam references first and unused shared
    copies are reclaimed; only then are the batch's new samples stored and
    their references added, so a corrected steam value never lingers in a
    shared entry.
    """
    if not candidates:
        return
    ordered = sorted(candidates)
    existing = store.list_sample_minutes(conn, trial_id, ordered)
    if existing:
        store.delete_sample_points(conn, trial_id, existing)
        released = [
            steam_minute
            for minute in existing
            for steam_minute in _lag_window(minute, max_lag)
        ]
        store.decref_steam_entries(conn, trial_id, released)
        store.reclaim_steam_entries(conn, trial_id)
    added: list[tuple[int, float]] = []
    for minute in ordered:
        moisture = raw[MOISTURE].get(minute)
        if moisture is None:  # absent record or explicitly missing
            continue
        steam_values: list[float] = []
        for steam_minute in _lag_window(minute, max_lag):
            steam = raw[STEAM].get(steam_minute)
            if steam is None:
                break
            steam_values.append(steam)
        else:
            store.insert_sample_point(conn, trial_id, minute, moisture)
            added.extend(zip(_lag_window(minute, max_lag), steam_values))
    if added:
        store.incref_steam_entries(conn, trial_id, added)


def _recompute_summary(
    store: Store, conn, trial_id: str, max_lag: int, now: str
) -> dict[str, Any]:
    rows = store.list_sample_points(conn, trial_id)
    steam = store.map_steam_entries(conn, trial_id)
    samples = [
        (
            row["moisture"],
            [steam[steam_minute] for steam_minute in _lag_window(row["minute"], max_lag)],
        )
        for row in rows
    ]
    count, correlations = summarize(samples, max_lag)
    store.update_summary(conn, trial_id, count, correlations, now)
    return {
        "sample_count": count,
        "correlations": [
            {"lag": lag, "pearson": value} for lag, value in enumerate(correlations)
        ],
        "updated_at": now,
    }


def apply_readings(
    store: Store,
    trial_id: str,
    steam_flow: Sequence[Reading],
    moisture: Sequence[Reading],
) -> dict[str, Any]:
    """Apply a batch of backfills / edits / missing marks atomically.

    Raises ``TrialNotFound`` when the trial does not exist.  On any exception
    the transaction rolls back, leaving readings, sample details and summary
    untouched.
    """
    now = _now()
    mutations: dict[str, set[datetime]] = {STEAM: set(), MOISTURE: set()}
    with store.transaction() as conn:
        trial = store.fetch_trial(conn, trial_id)
        if trial is None:
            raise TrialNotFound(trial_id)
        max_lag = int(trial["max_lag"])

        for series, readings in ((STEAM, steam_flow), (MOISTURE, moisture)):
            for reading in readings:
                store.upsert_reading(
                    conn,
                    trial_id,
                    series,
                    reading.key,
                    None if reading.missing else reading.value,
                    reading.missing,
                    now,
                )
                mutations[series].add(reading.minute)

        # Candidates are computed before the raw window is read so that the
        # one-hour read always covers every candidate's full lag window.
        candidates = _candidate_sample_minutes(mutations, max_lag)
        all_minutes = mutations[STEAM] | mutations[MOISTURE]
        raw = _read_neighbourhood_raw(store, conn, trial_id, all_minutes)
        _rebuild_sample_points(store, conn, trial_id, raw, candidates, max_lag)
        summary = _recompute_summary(store, conn, trial_id, max_lag, now)

    return {
        "trial_id": trial_id,
        "max_lag": max_lag,
        "applied": {
            "steam_flow": len(steam_flow),
            "moisture": len(moisture),
        },
        **summary,
    }


def analyze(store: Store, trial_id: str) -> dict[str, Any]:
    """Read the committed summary only; never touches the raw readings."""
    with store.snapshot() as conn:
        trial = store.fetch_trial(conn, trial_id)
        if trial is None:
            raise TrialNotFound(trial_id)
        summary = store.fetch_summary(conn, trial_id)
    if summary is None:  # defensive: a trial always has a summary row
        raise TrialNotFound(trial_id)
    correlations = json.loads(summary["correlations_json"])
    return {
        "trial_id": trial_id,
        "max_lag": int(trial["max_lag"]),
        "sample_count": int(summary["sample_count"]),
        "correlations": [
            {"lag": lag, "pearson": None if value is None else float(value)}
            for lag, value in enumerate(correlations)
        ],
        "updated_at": summary["updated_at"],
    }
