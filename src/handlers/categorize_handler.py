"""Categorization_Service Lambda entry point (``categorize-queue``).

This handler is the imperative shell around the pure ``core.categorize`` /
``core.month`` / ``core.dedupe`` logic. For each SQS message (one per
Bill_Record) it:

1. Loads the Bill_Record. If it carries a User Correction to the ``category``
   field, the Bedrock model is **not** called at all — the corrected Category is
   authoritative and is retained (Requirement 4.4). Otherwise it builds the
   categorization prompt from the extracted fields plus line-item names, makes
   **exactly one** ``invoke_model`` call (Requirement 21.3), parses the reply
   into a :class:`~core.categorize.CategoryVerdict`, and stores the Category and
   its Confidence_Score (Requirement 4.1). A below-threshold Category confidence
   drives the record into ``needs_review`` (Requirement 13.1).
2. Assigns the Expense_Month via :func:`core.month.assign_expense_month` using
   the User_Time_Zone and any ``expense_month`` correction, and stores the month
   plus the rule that produced it (Requirement 5.8).
3. Computes the Duplicate_Key and conditionally claims ``DUP#{hash}``. On a
   conflict the later record becomes ``suspected_duplicate`` with ``duplicate_of``
   pointing at the owning Bill_Record and the ``suspected_duplicate`` anomaly
   flag attached (Requirement 6.1).
4. Stamps ``late_arrival`` when a ``CLOSEOUT#{month}`` marker already exists for
   the assigned Expense_Month (Requirement 18.5), best-effort.
5. Persists the record, appends any Status-change Audit_Log entry, bumps
   ``pending_version`` and enqueues the FIFO ``publish-queue`` message keyed by
   ``user_id`` (``MessageGroupId = user_id``).

Error handling: a *terminal* Bedrock fault lets the record proceed with the
``Other`` / ``0.0`` fallback verdict (the parser already yields this for an
unusable reply, so the record simply lands in ``needs_review``). A *retryable*
Bedrock fault is re-raised so the SQS redrive machinery retries the message; the
handler reports it as a partial-batch failure (Requirement 4.5, 19.1).

This is a handler module, so it MAY import ``boto3`` and both the adapter and
core layers.

Validates: Requirements 4.1, 4.4, 4.5, 5.8, 6.1, 13.1, 18.5, 21.3.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from adapters.bedrock import BedrockClient, TerminalBedrockError
from adapters.ddb import BillRepository
from core.categorize import (
    CategoryVerdict,
    build_category_prompt,
    parse_category_response,
)
from core.confidence import evaluate_status
from core.dedupe import duplicate_key, duplicate_key_hash
from core.models import DEFAULT_TIME_ZONE, BillRecord, Status
from core.month import assign_expense_month
from core.status import AuditEntry, can_transition, transition
from obs.log_safe import log_event, pseudonymize_user

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

#: Environment variable holding the FIFO publish-queue URL. Read at call time so
#: a deployment (or a test) can set it without reimporting.
PUBLISH_QUEUE_URL_ENV: str = "PUBLISH_QUEUE_URL"

#: The SETTINGS item sort key (design.md, single-table design).
_SETTINGS_SK: str = "SETTINGS"

#: Max tokens for the categorization reply — a tiny JSON object.
_CATEGORY_MAX_TOKENS: int = 64

#: Confidence key recorded on ``field_confidences`` for the assigned Category so
#: the shared Needs_Review evaluation (13.1) can see it.
_CATEGORY_CONFIDENCE_KEY: str = "category"

#: Anomaly flag attached to a later-uploaded duplicate (6.1).
_SUSPECTED_DUPLICATE_FLAG: str = "suspected_duplicate"

#: The pipeline stage name used in structured logs (obs.log_safe allow-list).
_STAGE: str = "categorization"


# ---------------------------------------------------------------------------
# Lazy singletons (overridable in tests via the module attributes)
# ---------------------------------------------------------------------------

_repo: BillRepository | None = None
_bedrock: BedrockClient | None = None
_sqs: Any | None = None


def _repository() -> BillRepository:
    global _repo
    if _repo is None:
        _repo = BillRepository()
    return _repo


def _bedrock_client() -> BedrockClient:
    global _bedrock
    if _bedrock is None:
        _bedrock = BedrockClient()
    return _bedrock


def _sqs_client() -> Any:
    global _sqs
    if _sqs is None:
        import boto3

        _sqs = boto3.client("sqs")
    return _sqs


# ---------------------------------------------------------------------------
# Time zone resolution (best-effort read of User_Settings)
# ---------------------------------------------------------------------------


def _resolve_timezone(repo: BillRepository, user_id: str) -> ZoneInfo:
    """Return the User_Time_Zone, falling back to the default on any problem.

    The repository exposes no typed User_Settings accessor, so this reads the
    ``SETTINGS`` item directly and degrades gracefully: a missing item, a missing
    ``time_zone``, or an unknown IANA name all fall back to
    :data:`~core.models.DEFAULT_TIME_ZONE` so month assignment stays total.
    """
    tz_name = DEFAULT_TIME_ZONE
    try:
        from adapters.ddb import user_pk

        resp = repo._table.get_item(  # noqa: SLF001 - best-effort, no typed API
            Key={"PK": user_pk(user_id), "SK": _SETTINGS_SK}
        )
        item = resp.get("Item") or {}
        tz_name = item.get("time_zone") or DEFAULT_TIME_ZONE
    except Exception:  # pragma: no cover - defensive: any read failure -> default
        tz_name = DEFAULT_TIME_ZONE

    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ZoneInfo(DEFAULT_TIME_ZONE)


def _closeout_marker_exists(repo: BillRepository, user_id: str, month: str) -> bool:
    """Best-effort check for a ``CLOSEOUT#{month}`` marker (18.5).

    The repository has no typed close-out accessor, so this reads the item
    directly. Any read failure degrades to ``False`` (not late) rather than
    blocking categorization.
    """
    try:
        from adapters.ddb import user_pk

        resp = repo._table.get_item(  # noqa: SLF001 - best-effort, no typed API
            Key={"PK": user_pk(user_id), "SK": f"CLOSEOUT#{month}"}
        )
        return resp.get("Item") is not None
    except Exception:  # pragma: no cover - defensive
        return False


# ---------------------------------------------------------------------------
# Categorization
# ---------------------------------------------------------------------------


def _line_item_names(rec: BillRecord) -> Sequence[str]:
    """Line-item descriptions used to enrich the categorization prompt."""
    return [li.description for li in rec.fields.line_items if li.description]


def _categorize(rec: BillRecord) -> tuple[BillRecord, CategoryVerdict | None]:
    """Assign a Category to ``rec`` (Requirements 4.1, 4.4, 21.3).

    If the record carries a ``category`` Correction, the model is not called and
    the record is returned unchanged with a ``None`` verdict (4.4). Otherwise a
    single ``invoke_model`` call is made (21.3); a terminal Bedrock fault yields
    the ``Other`` / ``0.0`` fallback so the record can still proceed (4.5). The
    Category confidence is recorded on ``field_confidences`` so the shared
    Needs_Review evaluation can act on it (13.1).
    """
    if "category" in rec.corrections:
        # A User Correction to the Category is authoritative — skip Bedrock (4.4).
        return rec, None

    prompt = build_category_prompt(rec.fields, _line_item_names(rec))
    try:
        raw = _bedrock_client().invoke_model(prompt, max_tokens=_CATEGORY_MAX_TOKENS)
        verdict = parse_category_response(raw)
    except TerminalBedrockError:
        # Non-retryable: proceed with the unusable-reply fallback (Other / 0.0).
        verdict = parse_category_response("")

    new_confidences = dict(rec.field_confidences)
    new_confidences[_CATEGORY_CONFIDENCE_KEY] = verdict.confidence
    updated = replace(
        rec,
        category=verdict.category,
        category_confidence=verdict.confidence,
        field_confidences=new_confidences,
    )
    return updated, verdict


# ---------------------------------------------------------------------------
# Duplicate handling
# ---------------------------------------------------------------------------


def _add_anomaly_flag(flags: tuple[str, ...], flag: str) -> tuple[str, ...]:
    """Return ``flags`` with ``flag`` appended once, preserving order."""
    return tuple(dict.fromkeys((*flags, flag)))


def _resolve_duplicate(
    repo: BillRepository, rec: BillRecord
) -> tuple[BillRecord, AuditEntry | None]:
    """Claim the Duplicate_Key and reconcile Status accordingly (6.1).

    On a successful claim a still-``processing`` record with no low-confidence
    fields is confirmed. On a conflict the record becomes ``suspected_duplicate``
    with ``duplicate_of`` set to the owning Bill_Record and the
    ``suspected_duplicate`` anomaly flag attached (6.1). All Status changes route
    through :func:`core.status.transition`, the only permitted mutator.
    """
    dup_hash = duplicate_key_hash(duplicate_key(rec))
    claim = repo.claim_duplicate_key(rec.user_id, dup_hash, rec.bill_id)

    if not claim.claimed:
        owner = claim.existing.get("bill_id") if claim.existing else None
        if can_transition(rec.status, Status.SUSPECTED_DUPLICATE):
            moved, entry = transition(
                rec,
                Status.SUSPECTED_DUPLICATE,
                reason=_SUSPECTED_DUPLICATE_FLAG,
                actor="system",
            )
        else:  # pragma: no cover - defensive; processing/needs_review always can
            moved, entry = rec, None
        moved = replace(
            moved,
            duplicate_of=owner,
            anomaly_flags=_add_anomaly_flag(moved.anomaly_flags, _SUSPECTED_DUPLICATE_FLAG),
        )
        return moved, entry

    # Claimed: a clean, still-processing record graduates to confirmed. A record
    # already in needs_review (low confidence / amount_not_found) stays there.
    if rec.status == Status.PROCESSING:
        return transition(rec, Status.CONFIRMED, reason=None, actor="system")
    return rec, None


# ---------------------------------------------------------------------------
# Publish enqueue
# ---------------------------------------------------------------------------


def _enqueue_publish(user_id: str, pending_version: int) -> None:
    """Enqueue the FIFO publish-queue message keyed by ``user_id``.

    ``MessageGroupId = user_id`` serializes aggregation and sheet publication per
    user (design.md, ``publish-queue`` is FIFO). The message body carries the
    ``pending_version`` the publisher will race to claim. When the queue URL is
    unconfigured the send is skipped (best-effort) rather than failing the
    record.
    """
    queue_url = os.environ.get(PUBLISH_QUEUE_URL_ENV)
    if not queue_url:
        return
    _sqs_client().send_message(
        QueueUrl=queue_url,
        MessageBody=json.dumps({"user_id": user_id, "pending_version": pending_version}),
        MessageGroupId=user_id,
        MessageDeduplicationId=f"{user_id}:{pending_version}",
    )


# ---------------------------------------------------------------------------
# Per-record processing
# ---------------------------------------------------------------------------


def _parse_message(record: Mapping[str, Any]) -> tuple[str, str]:
    """Extract ``(user_id, bill_id)`` from one SQS record body."""
    body = json.loads(record["body"])
    return body["user_id"], body["bill_id"]


def _process_record(repo: BillRepository, record: Mapping[str, Any]) -> None:
    """Categorize, month-assign, dedupe, and re-enqueue one Bill_Record.

    Raises on a retryable fault (e.g. a retryable Bedrock error surfaced through
    ``invoke_model``) so the caller can report a partial-batch failure and let
    SQS redrive the message.
    """
    user_id, bill_id = _parse_message(record)
    rec = repo.get_bill(user_id, bill_id)
    if rec is None:
        # Nothing to do — a deleted or never-written record is not retryable.
        log_event(stage=_STAGE, bill_id=bill_id, user=pseudonymize_user(user_id),
                  error_code="record_not_found")
        return

    # 1. Category (skips Bedrock on a Category correction; 4.4, 4.1, 21.3).
    rec, _verdict = _categorize(rec)

    # 1b. Reconcile Needs_Review against all stored confidences (13.1).
    rec = evaluate_status(rec)

    # 2. Expense_Month in the User_Time_Zone (5.8).
    tz = _resolve_timezone(repo, user_id)
    uploaded_at = rec.uploaded_at or datetime.now(timezone.utc)
    corrected_month = rec.corrections.get("expense_month")
    assignment = assign_expense_month(rec.fields, uploaded_at, tz, corrected_month)
    rec = replace(rec, expense_month=assignment.month, month_rule=assignment.rule)

    # 3. Duplicate_Key claim + Status reconciliation (6.1).
    rec, audit_entry = _resolve_duplicate(repo, rec)

    # 4. Late-arrival stamp when the month is already closed out (18.5).
    if assignment.month and _closeout_marker_exists(repo, user_id, assignment.month):
        rec = replace(rec, late_arrival=True)

    # 5. Persist, audit, bump version, enqueue publish.
    repo.put_bill(rec)
    if audit_entry is not None:
        repo.append_audit(user_id, audit_entry)

    pending_version = repo.bump_pending_version(user_id)
    _enqueue_publish(user_id, pending_version)

    log_event(
        stage=_STAGE,
        bill_id=bill_id,
        status=rec.status,
        user=pseudonymize_user(user_id),
    )


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------


def handle(event: Mapping[str, Any], ctx: Any = None) -> dict[str, list[dict[str, str]]]:
    """SQS Lambda entry point with partial-batch failure reporting.

    Processes every record in the batch. A record that raises (a retryable
    fault) is reported in ``batchItemFailures`` so SQS redelivers only that
    message; successful records are not re-processed. Returns the standard
    ``{"batchItemFailures": [...]}`` response shape.
    """
    repo = _repository()
    failures: list[dict[str, str]] = []

    for record in event.get("Records", []):
        try:
            _process_record(repo, record)
        except Exception:
            message_id = record.get("messageId")
            if message_id is not None:
                failures.append({"itemIdentifier": message_id})

    return {"batchItemFailures": failures}
