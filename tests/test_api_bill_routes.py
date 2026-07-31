"""Unit tests for the API_Service bill routes (task 11.2).

These exercise ``handlers.api_handler.dispatch`` with in-memory fakes for the
repository and object store so no AWS access occurs. They cover listing and
filtering (20.2), the not-owned 404-empty contract (20.2), corrections with
Expense_Month recompute and retention (14.1, 14.4, 14.5), confirmation once every
low-confidence field is corrected (13.4), soft-delete idempotence and duplicate-key
release (15.1, 15.4, 15.5), hard image delete (15.6), duplicate resolution (6.4,
6.5), reprocess re-enqueue (19.4), and Audit_Log retrieval (22.6).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import handlers.api_handler as api
from core.dedupe import duplicate_key, duplicate_key_hash
from core.models import (
    BillRecord,
    DocumentType,
    ExtractedFields,
    MonthRule,
    Status,
    UserSettings,
)
from core.status import AuditEntry

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeRepo:
    def __init__(self) -> None:
        self.bills: dict[tuple[str, str], BillRecord] = {}
        self.settings: dict[str, UserSettings] = {}
        self.audits: list[tuple[str, AuditEntry]] = []
        self.released: list[tuple[str, str]] = []
        self.pending_bumps: int = 0

    def add(self, rec: BillRecord) -> BillRecord:
        self.bills[(rec.user_id, rec.bill_id)] = rec
        return rec

    def get_bill(self, user_id: str, bill_id: str) -> BillRecord | None:
        return self.bills.get((user_id, bill_id))

    def update_bill(self, rec: BillRecord) -> None:
        self.bills[(rec.user_id, rec.bill_id)] = rec

    def query_user(self, user_id: str) -> list[BillRecord]:
        return [b for (u, _), b in self.bills.items() if u == user_id]

    def get_settings(self, user_id: str) -> UserSettings | None:
        return self.settings.get(user_id)

    def append_audit(self, user_id: str, entry: AuditEntry, *, seq: int = 1) -> bool:
        self.audits.append((user_id, entry))
        return True

    def query_audit(self, user_id: str, bill_id: str) -> list[dict]:
        return [
            {
                "PK": f"USER#{user_id}",
                "SK": f"AUDIT#{bill_id}#x",
                "entity": "AUDIT",
                "bill_id": e.bill_id,
                "action": e.action,
                "field": e.field,
                "previous": e.previous,
                "next": e.next,
                "actor": e.actor,
            }
            for (u, e) in self.audits
            if u == user_id and e.bill_id == bill_id
        ]

    def release_duplicate_key(self, user_id: str, dup_hash: str) -> None:
        self.released.append((user_id, dup_hash))

    def bump_pending_version(self, user_id: str) -> int:
        self.pending_bumps += 1
        return self.pending_bumps


class FakeObjects:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete_object(self, key: str, *, bucket: str | None = None) -> None:
        self.deleted.append(key)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

USER = "user-1"


def _deps(repo: FakeRepo | None = None, objects: FakeObjects | None = None) -> api.Deps:
    return api.Deps(repo=repo or FakeRepo(), objects=objects or FakeObjects())


def _event(method: str, path: str, *, body=None, query=None, sub: str = USER) -> dict:
    event: dict = {
        "requestContext": {
            "http": {"method": method, "path": path},
            "authorizer": {"jwt": {"claims": {"sub": sub}}},
        },
        "rawPath": path,
    }
    if query:
        event["queryStringParameters"] = query
    if body is not None:
        event["body"] = json.dumps(body)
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
# GET /bills
# ---------------------------------------------------------------------------


def test_list_bills_returns_only_callers_records():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A"))
    repo.add(_bill(bill_id="B", user_id="other"))

    resp = api.dispatch(_event("GET", "/bills"), _deps(repo))

    assert resp["statusCode"] == 200
    ids = {b["bill_id"] for b in _body(resp)["bills"]}
    assert ids == {"A"}


def test_list_bills_filters_by_period_and_status():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A", expense_month="2024-06", status=Status.CONFIRMED))
    repo.add(_bill(bill_id="B", expense_month="2024-05", status=Status.CONFIRMED))
    repo.add(_bill(bill_id="C", expense_month="2024-06", status=Status.NEEDS_REVIEW))

    resp = api.dispatch(
        _event("GET", "/bills", query={"period": "2024-06", "status": "confirmed"}),
        _deps(repo),
    )

    ids = {b["bill_id"] for b in _body(resp)["bills"]}
    assert ids == {"A"}


def test_list_bills_filters_by_inclusive_range():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A", expense_month="2024-04"))
    repo.add(_bill(bill_id="B", expense_month="2024-05"))
    repo.add(_bill(bill_id="C", expense_month="2024-06"))
    repo.add(_bill(bill_id="D", expense_month="2024-07"))

    resp = api.dispatch(
        _event("GET", "/bills", query={"period": "2024-05..2024-06"}),
        _deps(repo),
    )

    ids = {b["bill_id"] for b in _body(resp)["bills"]}
    assert ids == {"B", "C"}


def test_list_bills_period_all_returns_every_month():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A", expense_month="2024-04"))
    repo.add(_bill(bill_id="B", expense_month="2024-07"))

    resp = api.dispatch(
        _event("GET", "/bills", query={"period": "all"}),
        _deps(repo),
    )

    ids = {b["bill_id"] for b in _body(resp)["bills"]}
    assert ids == {"A", "B"}


def test_list_bills_invalid_period_returns_400():
    repo = FakeRepo()
    repo.add(_bill(bill_id="A", expense_month="2024-06"))

    resp = api.dispatch(
        _event("GET", "/bills", query={"period": "2024/06"}),
        _deps(repo),
    )

    assert resp["statusCode"] == 400
    assert _body(resp)["error"] == "invalid_reporting_period"


# ---------------------------------------------------------------------------
# GET /bills/{bill_id}
# ---------------------------------------------------------------------------


def test_get_bill_returns_record():
    repo = FakeRepo()
    repo.add(_bill())
    resp = api.dispatch(_event("GET", "/bills/01BILL"), _deps(repo))
    assert resp["statusCode"] == 200
    assert _body(resp)["bill_id"] == "01BILL"


def test_get_bill_not_owned_is_404_empty():
    repo = FakeRepo()
    repo.add(_bill(user_id="other"))
    resp = api.dispatch(_event("GET", "/bills/01BILL"), _deps(repo))
    assert resp["statusCode"] == 404
    assert resp["body"] == ""


# ---------------------------------------------------------------------------
# PATCH /bills/{bill_id} — corrections (14.x, 13.4)
# ---------------------------------------------------------------------------


def test_patch_correction_wins_on_read_and_audits():
    repo = FakeRepo()
    repo.add(_bill())
    resp = api.dispatch(
        _event("PATCH", "/bills/01BILL", body={"field": "biller_name", "value": "Fixed"}),
        _deps(repo),
    )
    assert resp["statusCode"] == 200
    assert _body(resp)["biller_name"] == "Fixed"
    assert repo.get_bill(USER, "01BILL").biller_name == "Fixed"
    # Correction appended to the Audit_Log (14.7) and sheet version bumped (14.8).
    assert any(e.action == "correction" for _, e in repo.audits)
    assert repo.pending_bumps == 1


def test_patch_expense_month_correction_retained_directly():
    repo = FakeRepo()
    repo.add(_bill())
    resp = api.dispatch(
        _event("PATCH", "/bills/01BILL", body={"field": "expense_month", "value": "2024-01"}),
        _deps(repo),
    )
    stored = repo.get_bill(USER, "01BILL")
    assert stored.expense_month == "2024-01"
    assert stored.month_rule == MonthRule.CORRECTION
    assert _body(resp)["expense_month"] == "2024-01"


def test_patch_purchase_date_recomputes_expense_month():
    repo = FakeRepo()
    repo.settings[USER] = UserSettings(user_id=USER, time_zone="UTC")
    repo.add(_bill())  # receipt, purchase_date 2024-06-10 -> 2024-06
    api.dispatch(
        _event(
            "PATCH", "/bills/01BILL", body={"field": "purchase_date", "value": "2024-03-15"}
        ),
        _deps(repo),
    )
    stored = repo.get_bill(USER, "01BILL")
    assert stored.expense_month == "2024-03"
    assert stored.month_rule == MonthRule.PURCHASE_DATE


def test_patch_confirms_once_low_confidence_fields_corrected():
    repo = FakeRepo()
    repo.add(
        _bill(
            status=Status.NEEDS_REVIEW,
            field_confidences={"biller_name": 0.4},
            low_confidence_fields=("biller_name",),
        )
    )
    resp = api.dispatch(
        _event("PATCH", "/bills/01BILL", body={"field": "biller_name", "value": "Fixed"}),
        _deps(repo),
    )
    assert _body(resp)["status"] == "confirmed"
    assert repo.get_bill(USER, "01BILL").status == Status.CONFIRMED


def test_patch_rejects_uncorrectable_field():
    repo = FakeRepo()
    repo.add(_bill())
    resp = api.dispatch(
        _event("PATCH", "/bills/01BILL", body={"field": "bill_id", "value": "x"}),
        _deps(repo),
    )
    assert resp["statusCode"] == 400
    assert _body(resp)["error"] == "invalid_correction_field"


def test_patch_rejects_bad_date_value():
    repo = FakeRepo()
    repo.add(_bill())
    resp = api.dispatch(
        _event(
            "PATCH", "/bills/01BILL", body={"field": "purchase_date", "value": "not-a-date"}
        ),
        _deps(repo),
    )
    assert resp["statusCode"] == 400
    assert _body(resp)["error"] == "invalid_correction_value"


def test_patch_not_owned_is_404_empty():
    repo = FakeRepo()
    repo.add(_bill(user_id="other"))
    resp = api.dispatch(
        _event("PATCH", "/bills/01BILL", body={"field": "biller_name", "value": "x"}),
        _deps(repo),
    )
    assert resp["statusCode"] == 404
    assert resp["body"] == ""


# ---------------------------------------------------------------------------
# DELETE /bills/{bill_id} — soft delete (15.x)
# ---------------------------------------------------------------------------


def test_delete_soft_deletes_releases_key_and_audits():
    repo = FakeRepo()
    rec = repo.add(_bill())
    resp = api.dispatch(_event("DELETE", "/bills/01BILL"), _deps(repo))
    assert resp["statusCode"] == 200
    assert repo.get_bill(USER, "01BILL").status == Status.DELETED
    # Owning record's Duplicate_Key claim released (design.md).
    assert repo.released == [(USER, duplicate_key_hash(duplicate_key(rec)))]
    assert any(e.action == "status_change" for _, e in repo.audits)
    assert repo.pending_bumps == 1


def test_delete_is_idempotent_second_delete_changes_nothing():
    repo = FakeRepo()
    repo.add(_bill(status=Status.DELETED))
    resp = api.dispatch(_event("DELETE", "/bills/01BILL"), _deps(repo))
    assert resp["statusCode"] == 200
    assert repo.get_bill(USER, "01BILL").status == Status.DELETED
    # No audit, no key release, no version bump on a no-op second delete (15.5).
    assert repo.audits == []
    assert repo.released == []
    assert repo.pending_bumps == 0


def test_delete_suspected_duplicate_does_not_release_owner_key():
    repo = FakeRepo()
    repo.add(_bill(status=Status.SUSPECTED_DUPLICATE, duplicate_of="OTHER"))
    api.dispatch(_event("DELETE", "/bills/01BILL"), _deps(repo))
    assert repo.released == []


# ---------------------------------------------------------------------------
# DELETE /bills/{bill_id}/object — hard image delete (15.6)
# ---------------------------------------------------------------------------


def test_delete_object_removes_s3_objects_and_retains_record():
    repo = FakeRepo()
    objects = FakeObjects()
    repo.add(_bill(status=Status.DELETED, object_keys=("uploads/user-1/01BILL.jpg",)))
    resp = api.dispatch(_event("DELETE", "/bills/01BILL/object"), _deps(repo, objects))
    assert resp["statusCode"] == 200
    assert objects.deleted == ["uploads/user-1/01BILL.jpg"]
    stored = repo.get_bill(USER, "01BILL")
    assert stored is not None  # record retained
    assert stored.object_keys == ()
    assert any(e.action == "object_delete" for _, e in repo.audits)


# ---------------------------------------------------------------------------
# POST /bills/{bill_id}/resolve-duplicate (6.4, 6.5)
# ---------------------------------------------------------------------------


def test_resolve_duplicate_distinct_confirms():
    repo = FakeRepo()
    repo.add(
        _bill(
            status=Status.SUSPECTED_DUPLICATE,
            duplicate_of="OTHER",
            anomaly_flags=("suspected_duplicate",),
        )
    )
    resp = api.dispatch(
        _event("POST", "/bills/01BILL/resolve-duplicate", body={"distinct": True}),
        _deps(repo),
    )
    stored = repo.get_bill(USER, "01BILL")
    assert stored.status == Status.CONFIRMED
    assert stored.duplicate_of is None
    assert "suspected_duplicate" not in stored.anomaly_flags
    assert _body(resp)["status"] == "confirmed"


def test_resolve_duplicate_repeat_deletes():
    repo = FakeRepo()
    repo.add(_bill(status=Status.SUSPECTED_DUPLICATE, duplicate_of="OTHER"))
    resp = api.dispatch(
        _event("POST", "/bills/01BILL/resolve-duplicate", body={"distinct": False}),
        _deps(repo),
    )
    assert repo.get_bill(USER, "01BILL").status == Status.DELETED
    assert _body(resp)["status"] == "deleted"


def test_resolve_duplicate_requires_distinct_bool():
    repo = FakeRepo()
    repo.add(_bill(status=Status.SUSPECTED_DUPLICATE))
    resp = api.dispatch(
        _event("POST", "/bills/01BILL/resolve-duplicate", body={"distinct": "yes"}),
        _deps(repo),
    )
    assert resp["statusCode"] == 400


# ---------------------------------------------------------------------------
# POST /bills/{bill_id}/reprocess (19.4)
# ---------------------------------------------------------------------------


def test_reprocess_failed_moves_to_processing_and_enqueues(monkeypatch):
    repo = FakeRepo()
    repo.add(_bill(status=Status.FAILED, reason="extraction_failed", attempts=3))

    sent: list[dict] = []

    class _FakeSqs:
        def send_message(self, **kwargs):
            sent.append(kwargs)

    monkeypatch.setenv(api.EXTRACT_QUEUE_URL_ENV, "https://sqs/extract")
    monkeypatch.setattr(api, "_SQS", _FakeSqs())

    resp = api.dispatch(_event("POST", "/bills/01BILL/reprocess"), _deps(repo))

    stored = repo.get_bill(USER, "01BILL")
    assert stored.status == Status.PROCESSING
    assert stored.attempts == 0
    assert len(sent) == 1
    body = json.loads(sent[0]["MessageBody"])
    assert body == {"user_id": USER, "bill_id": "01BILL"}
    assert _body(resp)["status"] == "processing"


def test_reprocess_non_failed_is_rejected():
    repo = FakeRepo()
    repo.add(_bill(status=Status.CONFIRMED))
    resp = api.dispatch(_event("POST", "/bills/01BILL/reprocess"), _deps(repo))
    assert resp["statusCode"] == 409


# ---------------------------------------------------------------------------
# GET /bills/{bill_id}/audit (22.6)
# ---------------------------------------------------------------------------


def test_get_audit_returns_entries():
    repo = FakeRepo()
    repo.add(_bill())
    # Seed an audit entry via a correction.
    api.dispatch(
        _event("PATCH", "/bills/01BILL", body={"field": "biller_name", "value": "Fixed"}),
        _deps(repo),
    )
    resp = api.dispatch(_event("GET", "/bills/01BILL/audit"), _deps(repo))
    assert resp["statusCode"] == 200
    entries = _body(resp)["audit"]
    assert entries and entries[0]["action"] == "correction"
    # Single-table key columns are not leaked to the client.
    assert "PK" not in entries[0]


def test_get_audit_not_owned_is_404_empty():
    repo = FakeRepo()
    repo.add(_bill(user_id="other"))
    resp = api.dispatch(_event("GET", "/bills/01BILL/audit"), _deps(repo))
    assert resp["statusCode"] == 404
    assert resp["body"] == ""


def test_unauthenticated_request_is_401():
    resp = api.dispatch(
        {"requestContext": {"http": {"method": "GET", "path": "/bills"}}}, _deps()
    )
    assert resp["statusCode"] == 401


# ---------------------------------------------------------------------------
# GET /anomalies (task 15.3, Requirement 11.5)
# ---------------------------------------------------------------------------


def _unusual_increase_repo() -> FakeRepo:
    """Two confirmed Groceries bills whose month-over-month jump exceeds 25%.

    A ``2024-05`` subtotal of 1000 followed by a ``2024-06`` subtotal of 2000 is a
    +100% change, so the Aggregation_Engine attaches an ``unusual_increase``
    Anomaly to ``(2024-06, Groceries)`` (Requirement 10.5).
    """
    repo = FakeRepo()
    repo.add(
        _bill(
            bill_id="MAY",
            expense_month="2024-05",
            fields=ExtractedFields(
                document_type=DocumentType.RECEIPT,
                biller_name="Shop",
                purchase_date=date(2024, 5, 10),
                total_amount=1000,
                currency="INR",
            ),
        )
    )
    repo.add(
        _bill(
            bill_id="JUN",
            expense_month="2024-06",
            fields=ExtractedFields(
                document_type=DocumentType.RECEIPT,
                biller_name="Shop",
                purchase_date=date(2024, 6, 10),
                total_amount=2000,
                currency="INR",
            ),
        )
    )
    return repo


def test_anomalies_returns_flag_set_for_period():
    repo = _unusual_increase_repo()
    resp = api.dispatch(
        _event("GET", "/anomalies", query={"period": "2024-05..2024-06"}), _deps(repo)
    )
    assert resp["statusCode"] == 200
    anomalies = _body(resp)["anomalies"]
    assert "unusual_increase" in {a["flag"] for a in anomalies}
    # Every anomaly carries the full serialized shape shared with /totals.
    for a in anomalies:
        assert set(a) == {
            "flag",
            "month",
            "currency",
            "category",
            "biller",
            "bill_id",
            "detail",
        }


def test_anomalies_match_totals_anomalies_field():
    repo = _unusual_increase_repo()
    query = {"period": "2024-05..2024-06"}
    anomalies_resp = api.dispatch(_event("GET", "/anomalies", query=query), _deps(repo))
    totals_resp = api.dispatch(_event("GET", "/totals", query=query), _deps(repo))
    assert _body(anomalies_resp)["anomalies"] == _body(totals_resp)["anomalies"]


def test_anomalies_invalid_period_returns_400():
    repo = _unusual_increase_repo()
    resp = api.dispatch(
        _event("GET", "/anomalies", query={"period": "2024/06"}), _deps(repo)
    )
    assert resp["statusCode"] == 400
    assert _body(resp)["error"] == "invalid_reporting_period"


def test_anomalies_scoped_to_caller_returns_empty_for_other_user():
    repo = _unusual_increase_repo()  # records owned by USER only
    resp = api.dispatch(
        _event(
            "GET",
            "/anomalies",
            query={"period": "2024-05..2024-06"},
            sub="someone-else",
        ),
        _deps(repo),
    )
    assert resp["statusCode"] == 200
    assert _body(resp)["anomalies"] == []
