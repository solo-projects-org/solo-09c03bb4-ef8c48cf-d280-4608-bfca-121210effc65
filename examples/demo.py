#!/usr/bin/env python3
"""Runnable demo against the service started by docker compose.

Creates a trial with L=3, writes 90 minutes of synthetic steam/moisture
readings, marks one steam minute missing (标缺), backfills it (补回), then
prints the analysis summary.  Standard library only.

    python3 examples/demo.py [base_url]
"""

from __future__ import annotations

import json
import math
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
TRIAL = "demo-2026-01-01"
MAX_LAG = 3
START = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
MINUTES = 90


class HttpError(Exception):
    pass


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def minute_stamp(offset: int) -> str:
    return (START + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:00Z")


def main() -> None:
    status, body = call("GET", f"/trials/{TRIAL}")
    if status == 404:
        status, body = call(
            "POST", "/trials", {"trial_id": TRIAL, "max_lag": MAX_LAG}
        )
        if status != 201:
            raise SystemExit(f"could not create trial: {status} {body}")
        print("created trial:", json.dumps(body))
    elif status != 200:
        raise SystemExit(f"unexpected response: {status} {body}")
    else:
        print("reusing existing trial:", json.dumps(body))

    # Steam leads moisture by two minutes, plus a little noise on moisture.
    steam = [
        {
            "minute": minute_stamp(i),
            "value": round(10.0 + 3.0 * math.sin(i / 7.0), 4),
        }
        for i in range(-MAX_LAG, MINUTES)
    ]
    moisture = [
        {
            "minute": minute_stamp(i),
            "value": round(
                5.0 + 0.4 * (10.0 + 3.0 * math.sin((i - 2) / 7.0))
                + 0.05 * ((i * 7) % 5),
                4,
            ),
        }
        for i in range(0, MINUTES)
    ]
    status, body = call(
        "PUT",
        f"/trials/{TRIAL}/readings",
        {"steam_flow": steam, "moisture": moisture},
    )
    if status != 200:
        raise SystemExit(f"could not write readings: {status} {body}")
    print("applied:", body["applied"], "shared sample count:", body["sample_count"])

    gap = MAX_LAG + 20
    status, body = call(
        "PUT",
        f"/trials/{TRIAL}/readings",
        {"steam_flow": [{"minute": minute_stamp(gap), "missing": True}]},
    )
    print(
        f"marked steam {minute_stamp(gap)} missing; sample count:",
        body["sample_count"],
    )

    # Backfill the very minute just marked missing; the samples that needed it
    # come back and the summary returns to the pre-gap numbers.
    status, body = call(
        "PUT",
        f"/trials/{TRIAL}/readings",
        {"steam_flow": [steam[MAX_LAG + gap]]},
    )
    print(
        f"backfilled steam {minute_stamp(gap)}; sample count:",
        body["sample_count"],
    )

    _, analysis = call("GET", f"/trials/{TRIAL}/analysis")
    print(json.dumps(analysis, indent=2))
    best = max(
        (c for c in analysis["correlations"] if c["pearson"] is not None),
        key=lambda c: abs(c["pearson"]),
    )
    print(f"strongest lag: {best['lag']} minute(s), r = {best['pearson']:.4f}")


if __name__ == "__main__":
    main()
