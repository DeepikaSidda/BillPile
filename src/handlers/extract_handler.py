"""Extraction_Service Lambda entry point (design.md, "Extraction_Service").

Triggered by ``extract-queue``: each SQS message names one Bill_Record
(``user_id``, ``bill_id``) that Ingestion_Service created at Status
``processing``. This handler is pure orchestration — every decision about money,
document interpretation, confidence, and status lives in ``core`` and every AWS
call lives in an adapter (design.md, "Module boundaries"). Its job is:

1. Load the Bill_Record and the User's default currency.
2. Make the one paid ``AnalyzeExpense`` call via :func:`adapters.textract.analyze_expense`.
3. Interpret the payload with the pure :func:`core.extract_map.map_expense_document`.
4. Merge any stored User Corrections over the machine values
   (:func:`core.models.merge_corrections`) so a reprocess is deterministic (2.4).
5. Reconcile Needs_Review from the per-field Confidence_Scores
   (:func:`core.confidence.evaluate_status`, 13.1) and from a missing monetary
   total (``amount_not_found`` → ``needs_review``, 3.7).
6. Persist the Extracted_Fields plus per-field confidences and hand off to
   ``categorize-queue`` (3.8).

Failure handling (Requirements 19.1, 19.6):

* A :class:`adapters.textract.TerminalExtractionError` is non-retryable: the
  Bill_Record is moved straight to ``failed`` with the reason and the message is
  consumed (no retry).
* Any other error is retryable: the message's visibility is extended to
  ``2 ** attempt`` seconds (exponential backoff from 2s, 19.1), the attempt count
  is persisted on the record, and the message is reported as a batch-item failure
  so SQS redelivers it — up to the Retry_Limit, after which the record is failed
  and the message redrives to the DLQ (19.2).

Because :func:`map_expense_document` and :func:`merge_corrections` are pure and
deterministic over the same object bytes, re-running after a partial write stores
identical values — the same Bill_Record state as a single successful attempt
(2.4, 19.6). The Audit_Log append is conditional in the repository, so a replay
cannot double-append.

Validates: Requirements 2.4, 3.1, 3.7, 3.8, 13.1, 19.1, 19.6.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from typing import Any, Mapping

import boto3

from adapters.ddb import BillRepository
from adapters.textract import TerminalExtractionError, analyze_expense
from core.confidence import evaluate_status
from core.extract_map import AMOUNT_NOT_FOUND, map_expense_document
from core.models import BillRecord, Status, UserSettings, merge_corrections
from core.status import transition
from obs import log_safe

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

#: S3 bucket holding uploaded objects (``uploads/{user_id}/…``).
UPLOADS_BUCKET_ENV: str = "UPLOADS_BUCKET"

#: Destination queue URL for the next pipeline stage (Categorization_Service).
CATEGORIZE_QUEUE_URL_ENV: str = "CATEGORIZE_QUEUE_URL"

#: Optional explicit URL of this handler's own source queue. When unset, the URL
#: is derived from the message's ``eventSourceARN`` so ChangeMessageVisibility can
#: be issued without extra configuration.
EXTRACT_QUEUE_URL_ENV: str = "EXTRACT_QUEUE_URL"

#: Fallback default currency when the User has no stored Reporting_Currency.
#: Matches ``UserSettings`` default (``core.models``).
DEFAULT_CURRENCY_ENV: str = "DEFAULT_CURRENCY"
_FALLBACK_CURRENCY: str = "INR"

#: Maximum processing attempts for one upload event before the record is failed
#: and the message redrives to the DLQ (glossary Retry_Limit, Requirement 19.2).
RETRY_LIMIT: int = 3

#: Base of the exponential backoff, in seconds (Requirement 19.1: "starting at 2
#: seconds"). Visibility on the *n*-th attempt is ``_BACKOFF_BASE ** n``.
_BACKOFF_BASE: int = 2

#: The pipeline stage name for metrics/logs (``obs.log_safe``).
_STAGE = log_safe.STAGE_EXTRACTION


# ---------------------------------------------------------------------------
# Lazily-created SQS client
# ---------------------------------------------------------------------------

_SQS: Any | None = None


def _default_sqs() -> Any:
    """Return a process-wide SQS client, created on first use (warm-reuse)."""
    global _SQS
    if _SQS is None:
        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        _SQS = boto3.client("sqs", region_name=region)
    return _SQS


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_ms() -> int:
    """Monotonic-ish wall clock in milliseconds, for stage-duration metrics."""
    return int(time.time() * 1000)


def _receive_count(record: Mapping[str, Any]) -> int:
    """Return the SQS ``ApproximateReceiveCount`` for a message (1 on first receive)."""
    attributes = record.get("attributes") or {}
    raw = attributes.get("ApproximateReceiveCount")
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 1


def _queue_url_from_arn(arn: str | None) -> str | None:
    """Derive an SQS queue URL from its ARN.

    ``arn:aws:sqs:{region}:{account}:{name}`` →
    ``https://sqs.{region}.amazonaws.com/{account}/{name}``. Returns ``None`` when
    the ARN is missing or malformed so the caller can fall back to configuration.
    """
    if not arn:
        return None
    parts = arn.split(":")
    if len(parts) != 6 or parts[2] != "sqs":
        return None
    _, _, _, region, account, name = parts
    if not (region and account and name):
        return None
    return f"https://sqs.{region}.amazonaws.com/{account}/{name}"


def _source_queue_url(record: Mapping[str, Any]) -> str | None:
    """Resolve this handler's source queue URL from env or the message ARN."""
    return os.environ.get(EXTRACT_QUEUE_URL_ENV) or _queue_url_from_arn(
        record.get("eventSourceARN")
    )


def _load_default_currency(repo: BillRepository, user_id: str) -> str:
    """Return the User's default (first Reporting_Currency) currency (3.6).

    Reads User_Settings through the repository when it exposes a settings
    accessor; otherwise falls back to the ``DEFAULT_CURRENCY`` environment
    variable, then to :data:`_FALLBACK_CURRENCY`, so extraction never blocks on
    missing settings.
    """
    getter = getattr(repo, "get_settings", None)
    if callable(getter):
        settings = getter(user_id)
        if isinstance(settings, UserSettings) and settings.reporting_currencies:
            return settings.default_currency
    return os.environ.get(DEFAULT_CURRENCY_ENV) or _FALLBACK_CURRENCY


def _enqueue_categorize(sqs: Any, user_id: str, bill_id: str) -> None:
    """Hand a Bill_Record off to the Categorization_Service (Requirement 3.8)."""
    queue_url = os.environ.get(CATEGORIZE_QUEUE_URL_ENV)
    if not queue_url:
        raise RuntimeError(f"{CATEGORIZE_QUEUE_URL_ENV} is not configured")
    sqs.send_message(
        QueueUrl=queue_url,
        MessageBody=json.dumps({"user_id": user_id, "bill_id": bill_id}),
    )


# ---------------------------------------------------------------------------
# Core orchestration for one message
# ---------------------------------------------------------------------------


def process_record(record: Mapping[str, Any], *, repo: BillRepository, sqs: Any) -> None:
    """Extract one Bill_Record named by an SQS message.

    Raises on a retryable failure (after extending the message visibility and
    persisting the attempt count) so the caller reports it as a batch-item
    failure and SQS retries. A non-retryable :class:`TerminalExtractionError`
    is handled internally by moving the record to ``failed`` — the message is
    then consumed without a retry.
    """
    started = _now_ms()
    body = json.loads(record["body"])
    user_id = body["user_id"]
    bill_id = body["bill_id"]
    pseudonym = log_safe.pseudonymize_user(user_id)

    rec = repo.get_bill(user_id, bill_id)
    if rec is None:
        # Nothing to process — the record was deleted or never created. Consume
        # the message rather than retry a message that can never succeed.
        log_safe.log_event(
            stage=_STAGE, bill_id=bill_id, user=pseudonym, error_code="bill_not_found"
        )
        return

    if not rec.object_keys:
        # No stored object to analyze: a permanent data problem, not retryable.
        _fail(repo, rec, user_id, reason="object_key_missing")
        log_safe.log_event(
            stage=_STAGE,
            bill_id=bill_id,
            user=pseudonym,
            status=Status.FAILED.value,
            error_code="object_key_missing",
        )
        return

    bucket = os.environ.get(UPLOADS_BUCKET_ENV)
    if not bucket:
        raise RuntimeError(f"{UPLOADS_BUCKET_ENV} is not configured")
    object_key = rec.object_keys[0]
    default_currency = _load_default_currency(repo, user_id)

    try:
        doc = analyze_expense(bucket, object_key)
    except TerminalExtractionError as exc:
        # Non-retryable, document-level failure → failed, no retry (19.2).
        _fail(repo, rec, user_id, reason=exc.reason)
        log_safe.emit_metric(log_safe.METRIC_BILLS_FAILED, 1)
        log_safe.log_event(
            stage=_STAGE,
            bill_id=bill_id,
            user=pseudonym,
            status=Status.FAILED.value,
            error_code=exc.reason,
        )
        return
    except Exception as exc:  # noqa: BLE001 - classified below as retryable
        _handle_retryable(record, repo, rec, user_id, sqs, exc)
        raise

    # ---- Pure interpretation + correction merge (deterministic; 2.4) --------
    mapped = map_expense_document(doc, default_currency)
    merged_fields = merge_corrections(mapped.fields, rec.corrections)

    updated = replace(
        rec,
        fields=merged_fields,
        field_confidences=dict(mapped.field_confidences),
        attempts=_receive_count(record),
    )

    # ---- Needs_Review reconciliation ---------------------------------------
    # Any below-threshold Confidence_Score drives the record to needs_review and
    # records the offending fields (13.1).
    updated = evaluate_status(updated)

    audit_entries = []
    # No monetary total read → needs_review, reason amount_not_found (3.7). This
    # reason takes precedence in the reason column even if confidence already
    # moved the record to needs_review.
    if mapped.reason == AMOUNT_NOT_FOUND:
        if updated.status == Status.NEEDS_REVIEW:
            updated = replace(updated, reason=AMOUNT_NOT_FOUND)
        else:
            updated, entry = transition(
                updated, Status.NEEDS_REVIEW, reason=AMOUNT_NOT_FOUND, actor="system"
            )
            if entry is not None:
                audit_entries.append(entry)

    # ---- Persist + hand off -------------------------------------------------
    repo.update_bill(updated)
    for entry in audit_entries:
        repo.append_audit(user_id, entry)

    _enqueue_categorize(sqs, user_id, bill_id)

    if updated.status == Status.NEEDS_REVIEW:
        log_safe.emit_metric(log_safe.METRIC_BILLS_NEEDS_REVIEW, 1)
    log_safe.emit_stage_duration(_STAGE, _now_ms() - started)
    log_safe.log_event(
        stage=_STAGE,
        bill_id=bill_id,
        user=pseudonym,
        status=updated.status.value,
        duration_ms=_now_ms() - started,
    )


def _fail(
    repo: BillRepository, rec: BillRecord, user_id: str, *, reason: str
) -> None:
    """Move a Bill_Record to ``failed`` with ``reason`` and audit the change (19.2)."""
    moved, entry = transition(rec, Status.FAILED, reason=reason, actor="system")
    repo.update_bill(moved)
    if entry is not None:
        repo.append_audit(user_id, entry)


def _handle_retryable(
    record: Mapping[str, Any],
    repo: BillRepository,
    rec: BillRecord,
    user_id: str,
    sqs: Any,
    exc: Exception,
) -> None:
    """React to a retryable failure before it propagates (Requirement 19.1).

    Persists the attempt count on the record. When the Retry_Limit has been
    reached the record is moved to ``failed`` and the message is left to redrive
    to the DLQ (19.2); otherwise the message's visibility is extended to
    ``2 ** attempt`` seconds so SQS retries with exponential backoff (19.1).
    """
    attempt = _receive_count(record)
    error_code = type(exc).__name__

    if attempt >= RETRY_LIMIT:
        # Retry budget exhausted: settle the record as failed. The re-raise by
        # the caller lets SQS redrive the message to the DLQ (19.2).
        with_attempts = replace(rec, attempts=attempt)
        _fail(repo, with_attempts, user_id, reason="extraction_failed")
        log_safe.emit_metric(log_safe.METRIC_BILLS_FAILED, 1)
    else:
        repo.update_bill(replace(rec, attempts=attempt))
        queue_url = _source_queue_url(record)
        receipt_handle = record.get("receiptHandle")
        if queue_url and receipt_handle:
            sqs.change_message_visibility(
                QueueUrl=queue_url,
                ReceiptHandle=receipt_handle,
                VisibilityTimeout=_BACKOFF_BASE**attempt,
            )

    log_safe.log_event(
        stage=_STAGE,
        bill_id=rec.bill_id,
        user=log_safe.pseudonymize_user(user_id),
        status=rec.status.value,
        error_code=error_code,
    )


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------


def handle(event: Mapping[str, Any], ctx: Any) -> dict[str, list[dict[str, str]]]:
    """SQS Lambda entry point with partial-batch failure reporting.

    Processes each message independently. A message that raises is reported in
    ``batchItemFailures`` so SQS retries only that message and the successful
    ones are deleted (partial-batch response). Terminal failures are settled
    inside :func:`process_record` and therefore do not appear in the failure list.
    """
    repo = BillRepository()
    sqs = _default_sqs()

    failures: list[dict[str, str]] = []
    for record in event.get("Records", []):
        message_id = record.get("messageId")
        try:
            process_record(record, repo=repo, sqs=sqs)
        except Exception:  # noqa: BLE001 - reported as a retryable batch failure
            if message_id is not None:
                failures.append({"itemIdentifier": message_id})

    return {"batchItemFailures": failures}
