"""End-to-end tests through the HTTP API, plus targeted service-level checks."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import service
from app.db import MOISTURE, STEAM, Store
from app.main import create_app

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def minute(offset: int) -> str:
    return (BASE + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:00+00:00")


def reading(offset: int, value: float | None = None, missing: bool = False) -> dict:
    payload: dict = {"minute": minute(offset), "missing": missing}
    if value is not None:
        payload["value"] = value
    return payload


def ref_pearson(xs, ys):
    if len(xs) < 2:
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    if sxx == 0 or syy == 0:
        return None
    return sxy / math.sqrt(sxx * syy)


def make_trial(client, max_lag=2, trial_id="run-1"):
    response = client.post(
        "/trials", json={"trial_id": trial_id, "max_lag": max_lag}
    )
    assert response.status_code == 201, response.text
    return response.json()


def full_recompute(store: Store, trial_id: str, max_lag: int):
    """Reference implementation independent of the incremental path."""
    with store.snapshot() as conn:
        rows = conn.execute(
            "SELECT series, minute, value, missing FROM readings WHERE trial_id = ?",
            (trial_id,),
        ).fetchall()
    raw = {STEAM: {}, MOISTURE: {}}
    for row in rows:
        if not row["missing"]:
            raw[row["series"]][row["minute"]] = row["value"]
    moisture_minutes = sorted(raw[MOISTURE])
    samples = []
    for moisture_minute in moisture_minutes:
        t = datetime.fromisoformat(moisture_minute.replace("Z", "+00:00"))
        values = []
        for lag in range(max_lag + 1):
            key = (t - timedelta(minutes=lag)).strftime("%Y-%m-%dT%H:%M:00+00:00")
            if key not in raw[STEAM]:
                break
            values.append(raw[STEAM][key])
        else:
            samples.append((raw[MOISTURE][moisture_minute], values))
    count = len(samples)
    correlations = [
        ref_pearson([s[1][lag] for s in samples], [s[0] for s in samples])
        for lag in range(max_lag + 1)
    ] if count >= 2 else [None] * (max_lag + 1)
    return count, correlations


# ---------------------------------------------------------------------------
# trial creation / validation
# ---------------------------------------------------------------------------


def test_create_trial(client):
    body = make_trial(client, max_lag=5)
    assert body["trial_id"] == "run-1"
    assert body["max_lag"] == 5
    assert body["created_at"]


@pytest.mark.parametrize("max_lag", [0, 31, -1])
def test_max_lag_bounds_rejected(client, max_lag):
    response = client.post(
        "/trials", json={"trial_id": "bad", "max_lag": max_lag}
    )
    assert response.status_code == 422


def test_duplicate_trial_conflicts(client):
    make_trial(client)
    response = client.post(
        "/trials", json={"trial_id": "run-1", "max_lag": 2}
    )
    assert response.status_code == 409


def test_unknown_trial_404(client):
    assert client.get("/trials/nope").status_code == 404
    assert client.get("/trials/nope/analysis").status_code == 404
    response = client.put(
        "/trials/nope/readings",
        json={"steam_flow": [reading(0, 1.0)], "moisture": []},
    )
    assert response.status_code == 404


def test_reading_requires_value_xor_missing(client):
    make_trial(client)
    both = client.put(
        "/trials/run-1/readings",
        json={"steam_flow": [reading(0, 1.0, missing=True)]},
    )
    assert both.status_code == 422
    neither = client.put(
        "/trials/run-1/readings", json={"steam_flow": [reading(0)]}
    )
    assert neither.status_code == 422


def test_unaligned_minute_rejected(client):
    make_trial(client)
    response = client.put(
        "/trials/run-1/readings",
        json={
            "steam_flow": [
                {"minute": "2026-01-01T00:00:30Z", "value": 1.0}
            ]
        },
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# pairing rules
# ---------------------------------------------------------------------------


def test_only_complete_windows_are_sampled(client):
    make_trial(client, max_lag=2)
    steam = [reading(i, 10.0 + i) for i in range(0, 10)]
    moisture = [reading(i, 3.0 + 2 * i) for i in range(0, 10)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    body = client.get("/trials/run-1/analysis").json()
    # Minutes 0 and 1 have no steam for t-1 / t-2 -> only 2..9 qualify.
    assert body["sample_count"] == 8
    assert [c["lag"] for c in body["correlations"]] == [0, 1, 2]


def test_backfill_lifts_sample_count(client):
    make_trial(client, max_lag=2)
    steam = [reading(i, 10.0 + i) for i in range(0, 10)]
    moisture = [reading(i, 3.0 + 2 * i) for i in range(0, 10)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    assert client.get("/trials/run-1/analysis").json()["sample_count"] == 8

    response = client.put(
        "/trials/run-1/readings",
        json={"steam_flow": [reading(-2, 8.0), reading(-1, 9.0)]},
    )
    assert response.json()["sample_count"] == 10
    assert response.json()["applied"] == {"steam_flow": 2, "moisture": 0}


def test_missing_steam_drops_every_window_that_needs_it(client):
    make_trial(client, max_lag=2)
    steam = [reading(i, 10.0 + i) for i in range(-2, 10)]
    moisture = [reading(i, 3.0 + 2 * i) for i in range(0, 10)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    assert client.get("/trials/run-1/analysis").json()["sample_count"] == 10

    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": [reading(5, missing=True)]},
    )
    # Steam(5) is needed by moisture(5), moisture(6) and moisture(7).
    assert client.get("/trials/run-1/analysis").json()["sample_count"] == 7


def test_missing_moisture_drops_only_its_own_sample(client):
    make_trial(client, max_lag=2)
    steam = [reading(i, 10.0 + i) for i in range(-2, 10)]
    moisture = [reading(i, 3.0 + 2 * i) for i in range(0, 10)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    client.put(
        "/trials/run-1/readings",
        json={"moisture": [reading(5, missing=True)]},
    )
    assert client.get("/trials/run-1/analysis").json()["sample_count"] == 9


def test_unaligned_steam_gap_blocks_moisture(client):
    make_trial(client, max_lag=1)
    # steam at -1..9 except minute 4
    steam = [reading(i, 10.0 + i) for i in range(-1, 10) if i != 4]
    moisture = [reading(i, 3.0 + 2 * i) for i in range(0, 10)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    body = client.get("/trials/run-1/analysis").json()
    # t=4 needs steam 3 and 4; t=5 needs 4 and 5.
    assert body["sample_count"] == 8


# ---------------------------------------------------------------------------
# numeric rules
# ---------------------------------------------------------------------------


def test_correlations_match_reference_and_share_count(client, store):
    make_trial(client, max_lag=3)
    steam = [reading(i, 10.0 + i * 1.5) for i in range(-3, 15)]
    moisture = [reading(i, 4.0 + (i - 1) * 1.5 + 0.1 * (i % 2)) for i in range(0, 15)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    body = client.get("/trials/run-1/analysis").json()
    count, expected = full_recompute(store, "run-1", 3)
    assert body["sample_count"] == count == 15
    assert [c["pearson"] for c in body["correlations"]] == pytest.approx(
        expected, abs=1e-9
    )


def test_fewer_than_two_pairs_gives_nulls(client):
    make_trial(client, max_lag=2)
    client.put(
        "/trials/run-1/readings",
        json={
            "steam_flow": [reading(0, 1.0), reading(-1, 2.0), reading(-2, 3.0)],
            "moisture": [reading(0, 5.0)],
        },
    )
    body = client.get("/trials/run-1/analysis").json()
    assert body["sample_count"] == 1
    assert all(c["pearson"] is None for c in body["correlations"])


def test_constant_column_gives_null_for_that_lag(client):
    make_trial(client, max_lag=1)
    # Steam(t) is constant 7 at minutes 0..4, so lag 0 is a constant column.
    # Steam(t-1) is constant 7 for minutes 1..4 but 9 at minute 0, so the lag-1
    # column varies and must still produce a coefficient.
    steam = [reading(-1, 9.0)] + [reading(i, 7.0) for i in range(0, 5)]
    moisture = [reading(i, float(2 * i + 3)) for i in range(0, 5)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    body = client.get("/trials/run-1/analysis").json()
    by_lag = {c["lag"]: c["pearson"] for c in body["correlations"]}
    assert body["sample_count"] == 5
    assert by_lag[0] is None  # constant steam at lag 0 -> no coefficient
    expected_lag1 = ref_pearson([9.0, 7.0, 7.0, 7.0, 7.0], [3.0, 5.0, 7.0, 9.0, 11.0])
    assert by_lag[1] == pytest.approx(expected_lag1)


def test_one_sample_after_edit_gives_nulls(client):
    make_trial(client, max_lag=1)
    steam = [reading(i, float(i)) for i in range(-1, 4)]
    moisture = [reading(i, float(i)) for i in range(0, 4)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    client.put(
        "/trials/run-1/readings",
        json={
            "moisture": [reading(i, missing=True) for i in range(1, 4)]
        },
    )
    body = client.get("/trials/run-1/analysis").json()
    assert body["sample_count"] == 1
    assert all(c["pearson"] is None for c in body["correlations"])


# ---------------------------------------------------------------------------
# edits, backfill, marking missing and the incremental neighbourhood
# ---------------------------------------------------------------------------


def test_editing_a_value_updates_correlation(client, store):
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
        json={"moisture": [reading(3, 999.0)]},
    )
    after = client.get("/trials/run-1/analysis").json()
    assert after["sample_count"] == before["sample_count"] == 8
    assert after["correlations"] != before["correlations"]
    count, expected = full_recompute(store, "run-1", 1)
    assert [c["pearson"] for c in after["correlations"]] == pytest.approx(
        expected, abs=1e-9
    )


def test_incremental_result_equals_full_recompute_after_edits(client, store):
    make_trial(client, max_lag=4)
    steam = [reading(i, 2.0 + ((i * 7) % 11) * 0.5) for i in range(-4, 40)]
    moisture = [reading(i, 5.0 + ((i * 3) % 13) * 0.25) for i in range(0, 40)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    client.put(
        "/trials/run-1/readings",
        json={
            "steam_flow": [reading(12, 123.0), reading(13, missing=True)],
            "moisture": [reading(20, 1.0), reading(21, missing=True)],
        },
    )
    body = client.get("/trials/run-1/analysis").json()
    count, expected = full_recompute(store, "run-1", 4)
    assert body["sample_count"] == count
    assert [c["pearson"] for c in body["correlations"]] == pytest.approx(
        expected, abs=1e-9
    )


class RecordingStore(Store):
    """Wraps read_raw_window to record the ranges the mutation path reads."""

    def __init__(self, path):
        super().__init__(path)
        self.windows: list[tuple[str, str]] = []

    def read_raw_window(self, conn, trial_id, start, end):
        self.windows.append((start, end))
        return super().read_raw_window(conn, trial_id, start, end)


def test_mutation_reads_only_one_hour_around_each_minute(tmp_path):
    store = RecordingStore(str(tmp_path / "trial.db"))
    try:
        with TestClient(create_app(store)) as client:
            make_trial(client, max_lag=30)
            base = [reading(i, float(i)) for i in range(-30, 200)]
            client.put(
                "/trials/run-1/readings",
                json={"steam_flow": base, "moisture": base},
            )
            store.windows.clear()
            # Two mutations 5 hours apart must yield two narrow windows.
            client.put(
                "/trials/run-1/readings",
                json={
                    "steam_flow": [reading(100, 1.0)],
                    "moisture": [reading(400, 2.0)],
                },
            )
            assert len(store.windows) == 2
            for (start, end), anchor in zip(
                sorted(store.windows),
                [BASE + timedelta(minutes=100), BASE + timedelta(minutes=400)],
            ):
                start_dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
                end_dt = datetime.fromisoformat(end.replace("Z", "+00:00"))
                assert start_dt == anchor - timedelta(hours=1)
                assert end_dt == anchor + timedelta(hours=1)
    finally:
        store.close()


def test_mutation_does_not_touch_samples_far_outside_window(tmp_path):
    # A change at minute 300 cannot affect samples near minute 0 even at L=30.
    store = RecordingStore(str(tmp_path / "trial.db"))
    try:
        with TestClient(create_app(store)) as client:
            make_trial(client, max_lag=30)
            base = [reading(i, float((i * 5) % 17)) for i in range(-30, 400)]
            client.put(
                "/trials/run-1/readings",
                json={"steam_flow": base, "moisture": base},
            )
            store.windows.clear()
            client.put(
                "/trials/run-1/readings",
                json={"moisture": [reading(300, 42.0)]},
            )
            (start, end), = store.windows
            assert start == minute(300 - 60)
            assert end == minute(300 + 60)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# summary vs raw readings and atomicity
# ---------------------------------------------------------------------------


def test_analysis_reads_summary_not_raw_readings(client, store):
    make_trial(client, max_lag=2)
    steam = [reading(i, float(i + 1)) for i in range(-2, 10)]
    moisture = [reading(i, float(2 * i + 1)) for i in range(0, 10)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    before = client.get("/trials/run-1/analysis").json()

    # Wipe raw readings behind the service's back.  The summary must survive,
    # proving the query is answered from the stored summary.
    with store.transaction() as conn:
        conn.execute("DELETE FROM readings WHERE trial_id = 'run-1'")
        conn.execute("DELETE FROM sample_points WHERE trial_id = 'run-1'")
    after = client.get("/trials/run-1/analysis").json()
    assert after["sample_count"] == before["sample_count"]
    assert after["correlations"] == before["correlations"]


def test_failed_write_keeps_previous_version(client, store, monkeypatch):
    make_trial(client, max_lag=2)
    steam = [reading(i, float(i + 1)) for i in range(-2, 10)]
    moisture = [reading(i, float(2 * i + 1)) for i in range(0, 10)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    before = client.get("/trials/run-1/analysis").json()

    def boom(*args, **kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(service, "_rebuild_sample_points", boom)
    with pytest.raises(RuntimeError):
        service.apply_readings(
            store,
            "run-1",
            [service.Reading(BASE, 123.0, False)],
            [],
        )
    monkeypatch.undo()

    after = client.get("/trials/run-1/analysis").json()
    assert after["sample_count"] == before["sample_count"]
    assert after["correlations"] == before["correlations"]
    # The new reading must not have leaked in either.
    with store.snapshot() as conn:
        row = conn.execute(
            "SELECT value FROM readings WHERE trial_id = 'run-1' "
            "AND series = 'steam_flow' AND minute = ?",
            (minute(0),),
        ).fetchone()
    assert row["value"] == 1.0


def test_transient_failure_returns_500_and_keeps_old_version(
    client, store, monkeypatch, store_app
):
    make_trial(client, max_lag=2)
    steam = [reading(i, float(i + 1)) for i in range(-2, 10)]
    moisture = [reading(i, float(2 * i + 1)) for i in range(0, 10)]
    client.put(
        "/trials/run-1/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    before = client.get("/trials/run-1/analysis").json()

    def boom(*args, **kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(service, "_rebuild_sample_points", boom)
    response = store_app.put(
        "/trials/run-1/readings",
        json={"steam_flow": [reading(0, 999.0)]},
    )
    assert response.status_code == 500
    monkeypatch.undo()

    after = client.get("/trials/run-1/analysis").json()
    assert after["sample_count"] == before["sample_count"]
    assert after["correlations"] == before["correlations"]
