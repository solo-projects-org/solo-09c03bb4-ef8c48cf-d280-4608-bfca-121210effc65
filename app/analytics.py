"""Pure numeric helpers: Pearson correlation and summary assembly.

No I/O here, so the rules are easy to unit-test:

* a lag's coefficient is ``None`` when there are fewer than two samples or
  either column has exactly zero variance (a constant column);
* the shared sample count is the number of moisture minutes whose full lag
  window is present.
"""

from __future__ import annotations

import math
from typing import Iterable, Sequence


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Pearson r for equal-length non-empty sequences.

    Returns ``None`` if there are fewer than two pairs, lengths differ, or
    either series is constant.  The result is clamped to [-1, 1] and rounded to
    12 decimals so SQLite round-trips do not wobble the last bits.
    """
    if len(xs) != len(ys) or len(xs) < 2:
        return None
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxx = 0.0
    syy = 0.0
    sxy = 0.0
    for x, y in zip(xs, ys):
        dx = x - mean_x
        dy = y - mean_y
        sxx += dx * dx
        syy += dy * dy
        sxy += dx * dy
    if sxx == 0.0 or syy == 0.0:
        return None
    r = sxy / math.sqrt(sxx * syy)
    if r > 1.0:
        r = 1.0
    elif r < -1.0:
        r = -1.0
    return round(r, 12)


def summarize(
    samples: Iterable[tuple[float, Sequence[float]]], max_lag: int
) -> tuple[int, list[float | None]]:
    """Build (sample_count, per-lag coefficients) from complete samples.

    ``samples`` yields ``(moisture, steam_values)`` where ``steam_values[k]``
    is the steam reading ``k`` minutes before the moisture minute.  Every
    sample is complete for every lag by construction, so the same count is used
    for every coefficient (the "shared sample count").
    """
    moisture: list[float] = []
    steam: list[list[float]] = [[] for _ in range(max_lag + 1)]
    for moisture_value, steam_values in samples:
        moisture.append(moisture_value)
        for lag in range(max_lag + 1):
            steam[lag].append(steam_values[lag])
    count = len(moisture)
    if count < 2:
        return count, [None] * (max_lag + 1)
    correlations = [pearson(steam[lag], moisture) for lag in range(max_lag + 1)]
    return count, correlations
