"""Unit tests for the Month_Assigner (``core.month``).

Covers the full rule cascade, time-zone conversion, and the ``prev_month`` /
``next_month`` arithmetic (Requirement 5, Requirement 14.5).
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from core.models import DocumentType, ExtractedFields, MonthRule
from core.month import assign_expense_month, next_month, prev_month

KOLKATA = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def _uploaded(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


# --- Rule 0: CORRECTION (Requirement 14.5) --------------------------------


def test_correction_wins_over_everything():
    fields = ExtractedFields(
        document_type=DocumentType.BILL,
        billing_period_end=date(2024, 3, 31),
        purchase_date=date(2024, 1, 5),
    )
    result = assign_expense_month(fields, _uploaded(2024, 6, 1), KOLKATA, "2023-11")
    assert result.month == "2023-11"
    assert result.rule is MonthRule.CORRECTION
    assert result.reason is None


# --- Rule 1: BILLING_PERIOD_END (Requirement 5.2) -------------------------


def test_bill_uses_billing_period_end():
    fields = ExtractedFields(
        document_type=DocumentType.BILL,
        billing_period_end=date(2024, 3, 31),
        purchase_date=date(2024, 1, 5),
    )
    result = assign_expense_month(fields, _uploaded(2024, 6, 1), KOLKATA, None)
    assert result.month == "2024-03"
    assert result.rule is MonthRule.BILLING_PERIOD_END


def test_statement_uses_billing_period_end():
    fields = ExtractedFields(
        document_type=DocumentType.STATEMENT,
        billing_period_end=date(2024, 7, 15),
    )
    result = assign_expense_month(fields, _uploaded(2024, 6, 1), KOLKATA, None)
    assert result.month == "2024-07"
    assert result.rule is MonthRule.BILLING_PERIOD_END


# --- Rule 2: PURCHASE_DATE_FOR_BILL (Requirement 5.3) ---------------------


def test_bill_without_period_end_uses_purchase_date():
    fields = ExtractedFields(
        document_type=DocumentType.BILL,
        billing_period_end=None,
        purchase_date=date(2024, 2, 9),
    )
    result = assign_expense_month(fields, _uploaded(2024, 6, 1), KOLKATA, None)
    assert result.month == "2024-02"
    assert result.rule is MonthRule.PURCHASE_DATE_FOR_BILL


# --- Rule 3: PURCHASE_DATE (Requirement 5.4) ------------------------------


def test_receipt_uses_purchase_date():
    fields = ExtractedFields(
        document_type=DocumentType.RECEIPT,
        purchase_date=date(2024, 5, 20),
    )
    result = assign_expense_month(fields, _uploaded(2024, 6, 1), KOLKATA, None)
    assert result.month == "2024-05"
    assert result.rule is MonthRule.PURCHASE_DATE


# --- Rule 4: UPLOAD_DATE fallback (Requirement 5.5) -----------------------


def test_receipt_without_purchase_date_falls_back_to_upload():
    fields = ExtractedFields(document_type=DocumentType.RECEIPT)
    result = assign_expense_month(fields, _uploaded(2024, 6, 1), KOLKATA, None)
    assert result.month == "2024-06"
    assert result.rule is MonthRule.UPLOAD_DATE
    assert result.reason == "month_from_upload_date"


def test_bill_with_no_dates_falls_back_to_upload():
    fields = ExtractedFields(document_type=DocumentType.BILL)
    result = assign_expense_month(fields, _uploaded(2024, 8, 3), KOLKATA, None)
    assert result.month == "2024-08"
    assert result.rule is MonthRule.UPLOAD_DATE
    assert result.reason == "month_from_upload_date"


# --- Time-zone conversion (Requirement 5.6) -------------------------------


def test_upload_instant_converted_to_tz_crossing_month_boundary():
    # 2024-06-30 20:00 UTC is 2024-07-01 01:30 in Asia/Kolkata (+05:30).
    fields = ExtractedFields(document_type=DocumentType.RECEIPT)
    result = assign_expense_month(fields, _uploaded(2024, 6, 30, 20, 0), KOLKATA, None)
    assert result.month == "2024-07"
    assert result.rule is MonthRule.UPLOAD_DATE


def test_date_source_treated_as_midnight_in_tz():
    # A pure date stays on its own calendar month regardless of the zone offset.
    fields = ExtractedFields(
        document_type=DocumentType.RECEIPT,
        purchase_date=date(2024, 1, 1),
    )
    result = assign_expense_month(fields, _uploaded(2024, 6, 1), KOLKATA, None)
    assert result.month == "2024-01"


# --- prev_month / next_month ----------------------------------------------


def test_prev_month_within_year():
    assert prev_month("2024-06") == "2024-05"


def test_prev_month_crosses_year():
    assert prev_month("2024-01") == "2023-12"


def test_next_month_within_year():
    assert next_month("2024-06") == "2024-07"


def test_next_month_crosses_year():
    assert next_month("2024-12") == "2025-01"
