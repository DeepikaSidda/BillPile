"""Month_Assigner: derive the Expense_Month of a Bill_Record (Requirement 5).

The Expense_Month is a ``YYYY-MM`` string evaluated in the User_Time_Zone. A
single total function, :func:`assign_expense_month`, walks a fixed rule cascade
and returns on the first match, which is what makes "exactly one Expense_Month"
a total function (Requirement 5.1). The cascade order is, without exception:

    CORRECTION → BILLING_PERIOD_END → PURCHASE_DATE_FOR_BILL → PURCHASE_DATE
    → UPLOAD_DATE

Every source instant is converted to the User_Time_Zone before formatting the
``YYYY-MM`` value (Requirement 5.6). A ``date`` with no time component is treated
as midnight in that zone (Assumption 2). The chosen rule is returned so the
caller can store it on the Bill_Record (Requirement 5.7).

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore`` — it depends only on the standard library (``datetime``,
``zoneinfo``).

Validates: Requirements 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 14.5.
"""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from core.models import DocumentType, ExtractedFields, MonthAssignment, MonthRule

#: Reason recorded when the Expense_Month falls through to the upload timestamp
#: (Requirement 5.5).
MONTH_FROM_UPLOAD_DATE: str = "month_from_upload_date"

#: Document types treated as period-bearing bills for the cascade (Requirement
#: 5.2, 5.3).
_BILL_LIKE = (DocumentType.BILL, DocumentType.STATEMENT)


def _month_from_date(value: date, tz: ZoneInfo) -> str:
    """Format a ``date`` (no time component) as ``YYYY-MM`` in ``tz``.

    The date is treated as midnight in ``tz`` (Assumption 2). Because midnight on
    a calendar day never crosses a month boundary within the same zone, the
    resulting month is that of the date itself.
    """
    dt = datetime.combine(value, time.min, tzinfo=tz)
    return dt.strftime("%Y-%m")


def _month_from_instant(value: datetime, tz: ZoneInfo) -> str:
    """Format a tz-aware ``datetime`` as ``YYYY-MM`` after converting to ``tz``.

    A naive ``datetime`` is assumed to already be in ``tz``; a tz-aware value
    (such as the UTC upload timestamp) is converted first (Requirement 5.6).
    """
    if value.tzinfo is None:
        localized = value.replace(tzinfo=tz)
    else:
        localized = value.astimezone(tz)
    return localized.strftime("%Y-%m")


def assign_expense_month(
    fields: ExtractedFields,
    uploaded_at: datetime,
    tz: ZoneInfo,
    corrected_month: str | None,
) -> MonthAssignment:
    """Assign exactly one Expense_Month to a Bill_Record (Requirement 5).

    The cascade is evaluated in exactly this order and returns on the first
    match:

    0. ``corrected_month`` is set → use it verbatim, rule ``CORRECTION`` (14.5).
    1. ``document_type`` in {bill, statement} and ``billing_period_end`` present
       → derive from ``billing_period_end``, rule ``BILLING_PERIOD_END`` (5.2).
    2. ``document_type`` in {bill, statement}, no ``billing_period_end``, and
       ``purchase_date`` present → derive from ``purchase_date``, rule
       ``PURCHASE_DATE_FOR_BILL`` (5.3).
    3. ``document_type`` == receipt and ``purchase_date`` present → derive from
       ``purchase_date``, rule ``PURCHASE_DATE`` (5.4).
    4. otherwise → derive from ``uploaded_at``, rule ``UPLOAD_DATE`` with reason
       ``month_from_upload_date`` (5.5).

    Every source date is converted to ``tz`` before formatting (5.6). The chosen
    ``rule`` is returned on the :class:`MonthAssignment` (5.7).
    """
    # 0. A direct Expense_Month correction always wins (Requirement 14.5).
    if corrected_month is not None:
        return MonthAssignment(month=corrected_month, rule=MonthRule.CORRECTION)

    is_bill_like = fields.document_type in _BILL_LIKE

    # 1. Bill/statement with a billing period end (Requirement 5.2).
    if is_bill_like and fields.billing_period_end is not None:
        return MonthAssignment(
            month=_month_from_date(fields.billing_period_end, tz),
            rule=MonthRule.BILLING_PERIOD_END,
        )

    # 2. Bill/statement without a period end, falling back to purchase date
    #    (Requirement 5.3).
    if is_bill_like and fields.purchase_date is not None:
        return MonthAssignment(
            month=_month_from_date(fields.purchase_date, tz),
            rule=MonthRule.PURCHASE_DATE_FOR_BILL,
        )

    # 3. Receipt with a purchase date (Requirement 5.4).
    if fields.document_type == DocumentType.RECEIPT and fields.purchase_date is not None:
        return MonthAssignment(
            month=_month_from_date(fields.purchase_date, tz),
            rule=MonthRule.PURCHASE_DATE,
        )

    # 4. Total-function fallback: the upload timestamp (Requirement 5.5).
    return MonthAssignment(
        month=_month_from_instant(uploaded_at, tz),
        rule=MonthRule.UPLOAD_DATE,
        reason=MONTH_FROM_UPLOAD_DATE,
    )


def prev_month(month: str) -> str:
    """Return the calendar month immediately preceding ``month`` (``YYYY-MM``).

    Computed arithmetically on the string so a gap month needs no lookup table,
    e.g. ``prev_month("2024-01") == "2023-12"``.
    """
    year, mon = _split(month)
    if mon == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{mon - 1:02d}"


def next_month(month: str) -> str:
    """Return the calendar month immediately following ``month`` (``YYYY-MM``).

    Computed arithmetically on the string, e.g.
    ``next_month("2024-12") == "2025-01"``.
    """
    year, mon = _split(month)
    if mon == 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{mon + 1:02d}"


def _split(month: str) -> tuple[int, int]:
    """Parse a ``YYYY-MM`` string into ``(year, month)`` integers."""
    year_str, mon_str = month.split("-")
    return int(year_str), int(mon_str)
