"""Unit tests for the API_Service totals and sheet routes (task 11.3).

These exercise ``handlers.api_handler.dispatch`` with in-memory fakes so no AWS
access occurs. They cover the Reporting_Period parser (single month, inclusive
range, ``all``, default-to-current-month, and the ``start > end`` 400), the
totals payload shape (Month_Total, Category_Subtotal set, Category_Delta set,
Grand_Total, Anomaly_Flag set, needs-review count — 13.3, 16.5), the on-the-fly
CSV render restricted to a period (16.2), the ``period=all`` presigned GET, the
empty-period header + zero GRAND_TOTAL contract (16.4), and cross-user scoping
(20.3).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import handlers.api_handler as api
from core.aggregate import ALL_MONTHS
from core.models import (
    BillRecord,
    DocumentType,
    ExtractedFields,
    MonthRule,
    Status,
    UserSettings,
)
from core.period import InvalidReportingPeriod, parse_period

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

USER = "user-1"


class FakeRepo:
    def __init__(self) -> None:
        self.bills: dict[tuple[str, str], BillRecord] = {}
        self.settings: dict[str, UserSettings] = {}

    def add(self, rec: BillRecord) -> BillRecord:
        self.bills[(rec.user_id, rec.bill_id)] = rec
        return rec

    def query_user(self, user_id: str) -> list[BillRecord]:
        return [b for (u, _), b in self.bills.items() if u == user_id]

    def get_settings(self, user_id: str) -> UserSettings | None:
        return self.settings.get(user_id)


class FakeObjects:
    def __init__(self, url: str = "https://signed/expenses.csv") -> None:
        self.url = url
        self.presigned: list[str] = []

    def presign_get(self, key: str, *, bucket: str | None = None) -> str:
        self.presigned.append(key)
        return self.url


def _deps(repo: FakeRepo | None = None, objects: FakeObjects | None = None) -> api.Deps:
    return api.Deps(repo=repo or FakeRepo(), objects=objects or FakeObjects())


def _event(method: str, path: str, *, query=None, sub: str = USER) -> dict:
    event: dict = {
        "requestContext": {
            "http": {"method": method, "path": path},
            "authorizer": {"jwt": {"claims": {"sub": sub}}},
        },
        "rawPath": path,
    }
    if query:
        event["queryStringParameters"] = query
    return event


def _bill(**overrides) -> BillRecord:
    base = dict(
        bill_id="01BILL",
        user_id=USER,
        status=Status.CONFIRMED,
        fields=ExtractedFields(
            document_type=DocumentType.RECEIPT,
            biller_name="Shop",
            purchase_date=date(2024, 6, 10),
            total_amount=1500,
            currency="INR",
        ),
        uploaded_at=datetime(2024, 6, 1, tzinfo=timezone.utc),
        object_keys=("uploads/user-1/01BILL.jpg",),
        category="Groceries",
        expense_month="2024-06",
        month_rule=MonthRule.PURCHASE_DATE,
    )
    base.update(overrides)
    return BillRecord(**base)


def _body(resp: dict):
    return json.loads(resp["body"])


# ---------------------------------------------------------------------------
# Reporting_Period parser (Requirement 16.1, 16.3, 16.6)
# ---------------------------------------------------------------------------


def test_parse_period_single_month():
    period = parse_period("2024-06", "2024-09")
    assert period.start == "2024-06" and period.end == "2024-06"
    assert period.contains("2024-06") and not period.contains("2024-07")


def test_parse_period_inclusive_range():
    period = parse_period("2024-03..2024-05", "2024-09")
    assert period.start == "2024-03" and period.end == "2024-05"
    assert period.contains("2024-04")
    assert not period.contains("2024-02") and not period.contains("2024-06")


def test_parse_period_all_is_all_months():
    period = parse_period("all", "2024-09")
    assert period is ALL_MONTHS
    assert period.contains("1999-01") and period.contains("3000-12")


def test_parse_period_default_is_current_month():
    period = parse_period(None, "2024-09")
    assert period.start == "2024-09" and period.end == "2024-09"


def test_parse_period_start_after_end_raises():
    try:
        parse_period("2024-06..2024-03", "2024-09")
    except InvalidReportingPeriod:
        return
    raise AssertionError("expected InvalidReportingPeriod")


def test_parse_period_malformed_raises():
    try:
        parse_period("2024/06", "2024-09")
    except InvalidReportingPeriod:
        return
    raise AssertionError("expected InvalidReportingPeriod")


# ---------------------------------------------------------------------------
# GET /totals (13.3, 16.5)
# ---------------------------------------------------------------------------


def test_totals_returns_aggregate_set_for_period():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A", expense_month="2024-06", category="Groceries"))
    repo.add(
        _bill(
            bill_id="B",
            expense_month="2024-06",
            category="Utilities",
            fields=ExtractedFields(
                document_type=DocumentType.RECEIPT,
                biller_name="Power",
                purchase_date=date(2024, 6, 12),
                total_amount=800,
                currency="INR",
            ),
        )
    )
    repo.add(_bill(bill_id="C", expense_month="2024-05"))  # outside the period

    resp = api.dispatch(_event("GET", "/totals", query={"period": "2024-06"}), _deps(repo))

    assert resp["statusCode"] == 200
    body = _body(resp)
    # Grand total is only the two June bills (2300), May is excluded (16.2).
    assert body["grand_totals"] == [{"currency": "INR", "amount": 2300}]
    assert {"month": "2024-06", "currency": "INR", "amount": 2300} in body["month_totals"]
    cats = {(c["category"], c["amount"]) for c in body["category_subtotals"]}
    assert cats == {("Groceries", 1500), ("Utilities", 800)}


def test_totals_reports_needs_review_count():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A", expense_month="2024-06", status=Status.CONFIRMED))
    repo.add(_bill(bill_id="B", expense_month="2024-06", status=Status.NEEDS_REVIEW))

    resp = api.dispatch(_event("GET", "/totals", query={"period": "2024-06"}), _deps(repo))

    assert _body(resp)["needs_review_count"] == 1


def test_totals_invalid_period_is_400():
    resp = api.dispatch(
        _event("GET", "/totals", query={"period": "2024-06..2024-01"}), _deps(FakeRepo())
    )
    assert resp["statusCode"] == 400
    assert _body(resp)["error"] == "invalid_reporting_period"


def test_totals_scoped_to_caller():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A", expense_month="2024-06"))
    repo.add(_bill(bill_id="B", user_id="other", expense_month="2024-06"))

    resp = api.dispatch(_event("GET", "/totals", query={"period": "2024-06"}), _deps(repo))

    # Only the caller's single bill (1500) is counted, never the other user's.
    assert _body(resp)["grand_totals"] == [{"currency": "INR", "amount": 1500}]


# ---------------------------------------------------------------------------
# GET /sheet (16.2, 16.4)
# ---------------------------------------------------------------------------


def test_sheet_all_returns_presigned_url():
    objects = FakeObjects(url="https://signed/x")
    resp = api.dispatch(_event("GET", "/sheet", query={"period": "all"}), _deps(objects=objects))
    assert resp["statusCode"] == 200
    assert _body(resp) == {"url": "https://signed/x"}
    assert objects.presigned == [f"sheets/{USER}/expenses.csv"]


def test_sheet_period_renders_csv_restricted_to_period():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A", expense_month="2024-06"))
    repo.add(_bill(bill_id="B", expense_month="2024-05"))  # excluded from the render

    resp = api.dispatch(_event("GET", "/sheet", query={"period": "2024-06"}), _deps(repo))

    assert resp["statusCode"] == 200
    assert resp["headers"]["Content-Type"] == "text/csv"
    body = resp["body"]
    lines = body.split("\r\n")
    assert lines[0] == (
        "record_type,expense_month,date,biller,category,currency,amount,status,note"
    )
    # A DETAIL row for the June bill exists; the May month does not appear.
    assert any(ln.startswith("DETAIL,2024-06,") for ln in lines)
    assert not any(",2024-05," in ln for ln in lines)
    # GRAND_TOTAL of the single 1500 (15.00) June bill.
    assert any(ln.startswith("GRAND_TOTAL,,,,,INR,15.00,") for ln in lines)


def test_sheet_empty_period_returns_header_and_zero_grand_total():
    repo = FakeRepo()
    repo.settings[USER] = UserSettings(user_id=USER, reporting_currencies=("INR",))
    repo.add(_bill(bill_id="A", expense_month="2024-06"))

    resp = api.dispatch(_event("GET", "/sheet", query={"period": "2024-01"}), _deps(repo))

    assert resp["statusCode"] == 200
    lines = resp["body"].split("\r\n")
    assert lines[0].startswith("record_type,")
    assert lines[1] == "GRAND_TOTAL,,,,,INR,0.00,,"
    assert len(lines) == 2


def test_sheet_invalid_period_is_400():
    resp = api.dispatch(
        _event("GET", "/sheet", query={"period": "2024-09..2024-01"}), _deps(FakeRepo())
    )
    assert resp["statusCode"] == 400
    assert _body(resp)["error"] == "invalid_reporting_period"
