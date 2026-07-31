"""Unit tests for the Reporting_Period parser (``core.period``).

Covers the three accepted shapes (single month, inclusive range, ``all``), the
default-to-current-month behaviour, the ``start > end`` rejection, and malformed
tokens (Requirement 16.1, 16.3, 16.6).
"""

from __future__ import annotations

import pytest

from core.aggregate import ALL_MONTHS, ReportingPeriod
from core.period import InvalidReportingPeriod, parse_period

CURRENT = "2024-06"


# --- 16.1: single month ---------------------------------------------------


def test_single_month_yields_start_equals_end():
    result = parse_period("2024-03", CURRENT)
    assert result == ReportingPeriod(start="2024-03", end="2024-03")
    assert result.contains("2024-03")
    assert not result.contains("2024-02")
    assert not result.contains("2024-04")


# --- 16.1: inclusive range ------------------------------------------------


def test_inclusive_range():
    result = parse_period("2024-01..2024-03", CURRENT)
    assert result == ReportingPeriod(start="2024-01", end="2024-03")
    assert result.contains("2024-01")
    assert result.contains("2024-02")
    assert result.contains("2024-03")
    assert not result.contains("2023-12")
    assert not result.contains("2024-04")


def test_range_with_equal_start_and_end():
    result = parse_period("2024-05..2024-05", CURRENT)
    assert result == ReportingPeriod(start="2024-05", end="2024-05")


def test_range_surrounding_whitespace_is_tolerated():
    result = parse_period("  2024-01 .. 2024-03  ", CURRENT)
    assert result == ReportingPeriod(start="2024-01", end="2024-03")


# --- 16.1: the literal 'all' ----------------------------------------------


def test_all_returns_all_months_sentinel():
    result = parse_period("all", CURRENT)
    assert result is ALL_MONTHS
    assert result.all_months
    assert result.contains("1999-01")
    assert result.contains("2050-12")


def test_all_is_case_insensitive():
    assert parse_period("ALL", CURRENT) is ALL_MONTHS
    assert parse_period("All", CURRENT) is ALL_MONTHS


# --- 16.6: default to current month ---------------------------------------


def test_none_defaults_to_current_month():
    assert parse_period(None, CURRENT) == ReportingPeriod(start=CURRENT, end=CURRENT)


def test_empty_string_defaults_to_current_month():
    assert parse_period("", CURRENT) == ReportingPeriod(start=CURRENT, end=CURRENT)
    assert parse_period("   ", CURRENT) == ReportingPeriod(start=CURRENT, end=CURRENT)


# --- 16.3: start after end is rejected ------------------------------------


def test_start_after_end_raises():
    with pytest.raises(InvalidReportingPeriod):
        parse_period("2024-05..2024-01", CURRENT)


def test_start_after_end_across_year_raises():
    with pytest.raises(InvalidReportingPeriod):
        parse_period("2025-01..2024-12", CURRENT)


# --- malformed tokens raise -----------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "2024-13",  # month out of range
        "2024-00",  # month zero
        "2024-3",  # not zero-padded
        "2024/03",  # wrong separator
        "24-03",  # short year
        "March",  # not a date
        "2024-03..",  # missing end
        "..2024-03",  # missing start
        "2024-01..2024-02..2024-03",  # too many parts
        "2024-01..2024-13",  # malformed end
        "2024-99..2024-01",  # malformed start
    ],
)
def test_malformed_values_raise(raw: str):
    with pytest.raises(InvalidReportingPeriod):
        parse_period(raw, CURRENT)


def test_invalid_reporting_period_is_value_error():
    assert issubclass(InvalidReportingPeriod, ValueError)


# --- parser output feeds the aggregation engine directly ------------------


def test_result_is_a_reporting_period_usable_by_aggregate():
    result = parse_period("2024-02..2024-04", CURRENT)
    assert isinstance(result, ReportingPeriod)
    # contains() is exactly what aggregate() calls to filter records.
    assert [m for m in ("2024-01", "2024-02", "2024-03", "2024-04", "2024-05")
            if result.contains(m)] == ["2024-02", "2024-03", "2024-04"]
