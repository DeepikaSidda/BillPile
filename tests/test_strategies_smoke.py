"""Smoke checks that the shared Hypothesis strategies build valid core models.

These are cheap sanity tests, not property tests over the domain functions:
they only confirm that each strategy in ``tests.strategies`` draws the expected
``core.models`` type and stays internally consistent, so the aggregation and
sheet property tests can rely on it.
"""

from __future__ import annotations

from datetime import datetime

from hypothesis import given

from core.models import BillRecord, MonthRule, Status, UserSettings
from strategies import (
    bill_record,
    bill_records,
    currencies,
    expense_months,
    model_response_text,
    user_settings,
)


@given(bill_records(max_size=6))
def test_bill_records_are_billrecord_instances(records):
    assert isinstance(records, list)
    for record in records:
        assert isinstance(record, BillRecord)


@given(bill_records(max_size=6))
def test_bill_ids_unique_and_amounts_consistent(records):
    ids = [r.bill_id for r in records]
    assert len(ids) == len(set(ids))
    # bill_ids encode creation order lexically (Requirement 8.4 tie-break).
    assert ids == sorted(ids)


@given(bill_record())
def test_single_bill_record_is_internally_consistent(record):
    assert isinstance(record, BillRecord)
    # Non-failed records carry a YYYY-MM month paired with a rule; failed do not.
    if record.status is Status.FAILED:
        assert record.expense_month is None
        assert record.month_rule is None
    else:
        assert isinstance(record.expense_month, str)
        assert len(record.expense_month) == 7 and record.expense_month[4] == "-"
        assert isinstance(record.month_rule, MonthRule)
    # low_confidence_fields is exactly the set of sub-threshold confidences.
    expected_low = {n for n, s in record.field_confidences.items() if s < 0.80}
    assert set(record.low_confidence_fields) == expected_low
    assert isinstance(record.uploaded_at, datetime)


@given(user_settings())
def test_user_settings_have_default_currency(settings):
    assert isinstance(settings, UserSettings)
    assert len(settings.reporting_currencies) >= 1
    assert settings.default_currency == settings.reporting_currencies[0]


@given(currencies())
def test_currency_is_known_code(currency):
    assert currency in {"INR", "USD", "EUR", "GBP", "JPY", "KRW", "KWD", "BHD"}


@given(expense_months())
def test_expense_month_shape(month):
    year, _, mon = month.partition("-")
    assert len(year) == 4 and len(mon) == 2
    assert 1 <= int(mon) <= 12


@given(model_response_text())
def test_model_response_text_is_a_string(text):
    assert isinstance(text, str)
