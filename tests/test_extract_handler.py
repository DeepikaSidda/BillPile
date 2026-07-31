"""Unit tests for the Extraction_Service handler orchestration.

These exercise ``handlers.extract_handler.process_record`` and ``handle`` with
in-memory fakes for the repository and SQS client, and monkeypatched
``analyze_expense`` / ``map_expense_document`` so no AWS access occurs. They
cover the success hand-off (3.8), the ``amount_not_found`` and low-confidence
Needs_Review paths (3.7, 13.1), terminal failure (19.2), and the retryable
backoff path (19.1).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

import handlers.extract_handler as eh
from adapters.textract import TerminalExtractionError
from core.extract_map import AMOUNT_NOT_FOUND, MappedDocument
from core.models import BillRecord, DocumentType, ExtractedFields, Status

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeRepo:
    def __init__(self, rec: BillRecord | None = None) -> None:
        self.bills: dict[tuple[str, str], BillRecord] = {}
        if rec is not None:
            self.bills[(rec.user_id, rec.bill_id)] = rec
        self.audits: list = []

    def get_bill(self, user_id: str, bill_id: str) -> BillRecord | None:
        return self.bills.get((user_id, bill_id))

    def update_bill(self, rec: BillRecord) -> None:
        self.bills[(rec.user_id, rec.bill_id)] = rec

    def append_audit(self, user_id: str, entry, *, seq: int = 1) -> bool:
        self.audits.append((user_id, entry))
        return True


class FakeSqs:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.visibility_calls: list[dict] = []

    def send_message(self, **kwargs) -> None:
        self.sent.append(kwargs)

    def change_message_visibility(self, **kwargs) -> None:
        self.visibility_calls.append(kwargs)


# ---------------------------------------------------------------------------
# Fixtures / builders
# ---------------------------------------------------------------------------


def _bill(**overrides) -> BillRecord:
    base = dict(
        bill_id="01BILL",
        user_id="user-1",
        status=Status.PROCESSING,
        fields=ExtractedFields(document_type=DocumentType.RECEIPT),
        uploaded_at=datetime(2024, 6, 1, tzinfo=timezone.utc),
        object_keys=("uploads/user-1/01BILL.jpg",),
    )
    base.update(overrides)
    return BillRecord(**base)


def _sqs_record(receive_count: int = 1) -> dict:
    return {
        "messageId": "m-1",
        "receiptHandle": "rh-1",
        "eventSourceARN": "arn:aws:sqs:us-east-1:123456789012:extract-queue",
        "attributes": {"ApproximateReceiveCount": str(receive_count)},
        "body": json.dumps({"user_id": "user-1", "bill_id": "01BILL"}),
    }


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(eh.UPLOADS_BUCKET_ENV, "uploads-bucket")
    monkeypatch.setenv(eh.CATEGORIZE_QUEUE_URL_ENV, "https://sqs/categorize")


def _mapped(*, amount: int | None = 1500, confidences=None, reason=None) -> MappedDocument:
    fields = ExtractedFields(
        document_type=DocumentType.RECEIPT,
        biller_name="Shop",
        total_amount=amount,
        currency="INR",
    )
    return MappedDocument(
        fields=fields,
        field_confidences=confidences or {"biller_name": 0.99, "total_amount": 0.97},
        reason=reason,
    )


# ---------------------------------------------------------------------------
# Success path (3.1, 3.8)
# ---------------------------------------------------------------------------


def test_success_writes_fields_and_enqueues_categorize(monkeypatch):
    repo = FakeRepo(_bill())
    sqs = FakeSqs()
    monkeypatch.setattr(eh, "analyze_expense", lambda b, k: {"raw": True})
    monkeypatch.setattr(eh, "map_expense_document", lambda doc, cur: _mapped())

    eh.process_record(_sqs_record(), repo=repo, sqs=sqs)

    stored = repo.get_bill("user-1", "01BILL")
    assert stored.fields.total_amount == 1500
    assert stored.field_confidences["biller_name"] == pytest.approx(0.99)
    # Handed off to the categorize queue exactly once (3.8).
    assert len(sqs.sent) == 1
    body = json.loads(sqs.sent[0]["MessageBody"])
    assert body == {"user_id": "user-1", "bill_id": "01BILL"}


def test_corrections_win_over_machine_values(monkeypatch):
    repo = FakeRepo(_bill(corrections={"biller_name": "Corrected Name"}))
    sqs = FakeSqs()
    monkeypatch.setattr(eh, "analyze_expense", lambda b, k: {})
    monkeypatch.setattr(eh, "map_expense_document", lambda doc, cur: _mapped())

    eh.process_record(_sqs_record(), repo=repo, sqs=sqs)

    stored = repo.get_bill("user-1", "01BILL")
    # merge_corrections applied: the corrected biller wins (2.4/14.3).
    assert stored.fields.biller_name == "Corrected Name"


# ---------------------------------------------------------------------------
# amount_not_found → needs_review (3.7)
# ---------------------------------------------------------------------------


def test_amount_not_found_sets_needs_review(monkeypatch):
    repo = FakeRepo(_bill())
    sqs = FakeSqs()
    monkeypatch.setattr(eh, "analyze_expense", lambda b, k: {})
    monkeypatch.setattr(
        eh,
        "map_expense_document",
        lambda doc, cur: _mapped(
            amount=None, confidences={"biller_name": 0.99}, reason=AMOUNT_NOT_FOUND
        ),
    )

    eh.process_record(_sqs_record(), repo=repo, sqs=sqs)

    stored = repo.get_bill("user-1", "01BILL")
    assert stored.status == Status.NEEDS_REVIEW
    assert stored.reason == AMOUNT_NOT_FOUND
    # Still handed off to categorization (3.8).
    assert len(sqs.sent) == 1


# ---------------------------------------------------------------------------
# low confidence → needs_review (13.1)
# ---------------------------------------------------------------------------


def test_low_confidence_sets_needs_review(monkeypatch):
    repo = FakeRepo(_bill())
    sqs = FakeSqs()
    monkeypatch.setattr(eh, "analyze_expense", lambda b, k: {})
    monkeypatch.setattr(
        eh,
        "map_expense_document",
        lambda doc, cur: _mapped(confidences={"biller_name": 0.4, "total_amount": 0.97}),
    )

    eh.process_record(_sqs_record(), repo=repo, sqs=sqs)

    stored = repo.get_bill("user-1", "01BILL")
    assert stored.status == Status.NEEDS_REVIEW
    assert "biller_name" in stored.low_confidence_fields


# ---------------------------------------------------------------------------
# Terminal failure (19.2)
# ---------------------------------------------------------------------------


def test_terminal_error_moves_to_failed_without_retry(monkeypatch):
    repo = FakeRepo(_bill())
    sqs = FakeSqs()

    def boom(bucket, key):
        raise TerminalExtractionError("unsupported_document", code="UnsupportedDocumentException")

    monkeypatch.setattr(eh, "analyze_expense", boom)

    # Does not raise: terminal failures are consumed, not retried.
    eh.process_record(_sqs_record(), repo=repo, sqs=sqs)

    stored = repo.get_bill("user-1", "01BILL")
    assert stored.status == Status.FAILED
    assert stored.reason == "unsupported_document"
    assert sqs.sent == []
    assert sqs.visibility_calls == []


# ---------------------------------------------------------------------------
# Retryable failure (19.1)
# ---------------------------------------------------------------------------


def test_retryable_error_sets_backoff_and_raises(monkeypatch):
    repo = FakeRepo(_bill())
    sqs = FakeSqs()

    def boom(bucket, key):
        raise RuntimeError("throttled")

    monkeypatch.setattr(eh, "analyze_expense", boom)

    with pytest.raises(RuntimeError):
        eh.process_record(_sqs_record(receive_count=2), repo=repo, sqs=sqs)

    # Visibility extended to 2 ** attempt seconds (attempt=2 → 4s).
    assert len(sqs.visibility_calls) == 1
    assert sqs.visibility_calls[0]["VisibilityTimeout"] == 4
    # Attempt count persisted on the record.
    assert repo.get_bill("user-1", "01BILL").attempts == 2
    # Not failed while retries remain.
    assert repo.get_bill("user-1", "01BILL").status == Status.PROCESSING


def test_retry_limit_reached_marks_failed(monkeypatch):
    repo = FakeRepo(_bill())
    sqs = FakeSqs()

    def boom(bucket, key):
        raise RuntimeError("still throttled")

    monkeypatch.setattr(eh, "analyze_expense", boom)

    with pytest.raises(RuntimeError):
        eh.process_record(_sqs_record(receive_count=eh.RETRY_LIMIT), repo=repo, sqs=sqs)

    stored = repo.get_bill("user-1", "01BILL")
    assert stored.status == Status.FAILED
    assert stored.attempts == eh.RETRY_LIMIT
    # No visibility change on the final attempt (message redrives to DLQ).
    assert sqs.visibility_calls == []


# ---------------------------------------------------------------------------
# handle() partial-batch reporting
# ---------------------------------------------------------------------------


def test_handle_reports_partial_batch_failures(monkeypatch):
    rec = _bill()
    repo = FakeRepo(rec)
    sqs = FakeSqs()
    monkeypatch.setattr(eh, "BillRepository", lambda: repo)
    monkeypatch.setattr(eh, "_default_sqs", lambda: sqs)

    calls = {"n": 0}

    def flaky(record, *, repo, sqs):  # noqa: ARG001
        calls["n"] += 1
        if record["messageId"] == "bad":
            raise RuntimeError("retry me")

    monkeypatch.setattr(eh, "process_record", flaky)

    event = {
        "Records": [
            {"messageId": "good"},
            {"messageId": "bad"},
        ]
    }
    result = eh.handle(event, ctx=None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "bad"}]}
