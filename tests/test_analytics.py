"""Unit tests for the numeric rules (no FastAPI, no database)."""

from __future__ import annotations

import pytest

from app.analytics import pearson, summarize


def test_pearson_perfect_positive():
    assert pearson([1, 2, 3], [2, 4, 6]) == pytest.approx(1.0)


def test_pearson_perfect_negative():
    assert pearson([1, 2, 3], [6, 4, 2]) == pytest.approx(-1.0)


def test_pearson_needs_two_pairs():
    assert pearson([], []) is None
    assert pearson([1.0], [2.0]) is None


def test_pearson_constant_column_is_none():
    assert pearson([1, 2, 3], [5, 5, 5]) is None
    assert pearson([5, 5, 5], [1, 2, 3]) is None


def test_pearson_mismatched_lengths_is_none():
    assert pearson([1, 2, 3], [1, 2]) is None


def test_summarize_reports_count_when_variance_is_zero():
    # Two complete samples is enough for a count, but constant steam gives None.
    samples = [(1.0, [4.0, 4.0, 4.0]), (2.0, [4.0, 4.0, 4.0])]
    count, correlations = summarize(samples, max_lag=2)
    assert count == 2
    assert correlations == [None, None, None]


def test_summarize_single_sample_gives_none_per_lag():
    count, correlations = summarize([(1.0, [1.0, 0.0, 0.0])], max_lag=2)
    assert count == 1
    assert correlations == [None, None, None]


def test_summarize_computes_each_lag_with_same_count():
    # moisture(t) perfectly tracks steam(t-1): lag 1 should be 1, lag 0 not.
    samples = [
        (10.0, [0.0, 10.0]),
        (20.0, [0.0, 20.0]),
        (30.0, [0.0, 30.0]),
    ]
    count, correlations = summarize(samples, max_lag=1)
    assert count == 3
    assert correlations[0] is None  # steam at lag 0 is constant
    assert correlations[1] == pytest.approx(1.0)
