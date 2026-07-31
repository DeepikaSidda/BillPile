"""Reporting_Period parser: turn a raw request value into a :class:`ReportingPeriod`.

This is the canonical parser for the Reporting_Period a User selects on a
totals or sheet request (Requirement 16). It accepts exactly three shapes:

* a single ``YYYY-MM`` month → a period with ``start == end`` (16.1);
* an inclusive ``YYYY-MM..YYYY-MM`` range → a bounded period (16.1);
* the literal ``all`` → the :data:`~core.aggregate.ALL_MONTHS` sentinel (16.1).

A missing or empty value defaults to ``current_month`` (16.6). A range whose
start is later than its end is rejected with :class:`InvalidReportingPeriod`,
which the API maps to HTTP 400 ``invalid_reporting_period`` (16.3). Every month
token must be a zero-padded ``YYYY-MM`` with a month in ``01``–``12``; anything
else is malformed and also raises :class:`InvalidReportingPeriod`.

The result is the very :class:`~core.aggregate.ReportingPeriod` the
Aggregation_Engine consumes, so ``aggregate(records, settings, today,
parse_period(raw, current))`` restricts the totals with no further translation
(design.md, "Reporting_Period restriction"). ``core.period`` is the single
source of truth; the API's local parser is refactored onto it in task 18.3.

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore`` — it depends only on the standard library (``re``) and other
``core`` modules.

Validates: Requirements 16.1, 16.3, 16.6.
"""

from __future__ import annotations

import re

from core.aggregate import ALL_MONTHS, ReportingPeriod

#: The literal request value selecting every Expense_Month (16.1).
_ALL = "all"

#: Separator between the start and end of an inclusive range (``YYYY-MM..YYYY-MM``).
_RANGE_SEP = ".."

#: A zero-padded ``YYYY-MM`` month token with the month constrained to 01–12.
#: A four-or-more digit year keeps ordinary string comparison order-correct
#: within the four-digit range the System uses.
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class InvalidReportingPeriod(ValueError):
    """Raised when a raw Reporting_Period value cannot be parsed (Requirement 16.3).

    Covers a malformed month token, a malformed overall shape, and a range whose
    start is later than its end. The API maps this to HTTP 400 with the error
    code ``invalid_reporting_period``.
    """


def _validate_month(token: str) -> str:
    """Return ``token`` if it is a well-formed ``YYYY-MM`` month, else raise.

    The month must be zero-padded with a component in ``01``–``12`` so that
    ordinary string comparison orders months correctly (the property the
    :class:`ReportingPeriod` bounds rely on).
    """
    if not _MONTH_RE.match(token):
        raise InvalidReportingPeriod(f"invalid month {token!r}: expected YYYY-MM")
    return token


def parse_period(raw: str | None, current_month: str) -> ReportingPeriod:
    """Parse a raw Reporting_Period value into a :class:`ReportingPeriod` (Requirement 16).

    Accepts a single ``YYYY-MM`` month, an inclusive ``YYYY-MM..YYYY-MM`` range,
    or the literal ``all`` (16.1). A ``None`` or blank value defaults to
    ``current_month`` (16.6). A range whose start is later than its end, or any
    malformed token, raises :class:`InvalidReportingPeriod` (16.3).

    The returned period is the exact value :func:`core.aggregate.aggregate`
    filters on, so no further translation is needed at the call site.
    """
    # 16.6: an omitted or empty value defaults to the current Expense_Month.
    if raw is None:
        return _single(current_month)
    value = raw.strip()
    if not value:
        return _single(current_month)

    # 16.1: the literal 'all' selects every month, case-insensitively.
    if value.lower() == _ALL:
        return ALL_MONTHS

    # 16.1: an inclusive start..end range.
    if _RANGE_SEP in value:
        parts = value.split(_RANGE_SEP)
        if len(parts) != 2:
            raise InvalidReportingPeriod(
                f"invalid reporting period {raw!r}: expected START..END"
            )
        start = _validate_month(parts[0].strip())
        end = _validate_month(parts[1].strip())
        # 16.3: a start later than the end is rejected.
        if start > end:
            raise InvalidReportingPeriod(
                f"reporting period start {start!r} is after end {end!r}"
            )
        return ReportingPeriod(start=start, end=end)

    # 16.1: a single month is a period with start == end.
    return _single(_validate_month(value))


def _single(month: str) -> ReportingPeriod:
    """Return the single-month :class:`ReportingPeriod` for ``month`` (start == end)."""
    validated = _validate_month(month)
    return ReportingPeriod(start=validated, end=validated)
