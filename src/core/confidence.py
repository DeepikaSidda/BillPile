"""Confidence evaluation and the Needs_Review lifecycle for Bill_Records.

A Bill_Record carries a per-field map of Confidence_Scores (``field_confidences``)
produced by the extraction and categorization stages. Any stored score strictly
below the Confidence_Threshold (0.80, ``core.models.CONFIDENCE_THRESHOLD``) drives
the record into Status ``needs_review`` and each offending field is recorded on
``low_confidence_fields`` so the reviewer knows exactly what to fix
(Requirement 13.1). A record leaves review once the User has supplied a Correction
for every recorded low-confidence field (Requirement 13.4).

Per design.md ("Module boundaries") this module imports only the standard library
and other ``core`` modules — never ``boto3`` or ``botocore``.

Validates: Requirements 13.1 (a below-threshold score sets ``needs_review`` and
records the offending fields) and 13.4 (a Correction for every recorded
low-confidence field resolves the review).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping

from core.models import CONFIDENCE_THRESHOLD, BillRecord, Status
from core.status import can_transition, transition


def low_confidence_fields(
    confidences: Mapping[str, float],
    threshold: float = CONFIDENCE_THRESHOLD,
) -> tuple[str, ...]:
    """Return the field names whose Confidence_Score is *strictly* below ``threshold``.

    A score exactly equal to the threshold (e.g. ``0.80``) is acceptable and is
    **not** returned; only scores below it are surfaced (Requirement 13.1,
    glossary Confidence_Threshold). The result is sorted so callers get a
    deterministic, order-independent tuple regardless of mapping iteration order.
    """
    return tuple(
        sorted(name for name, score in confidences.items() if score < threshold)
    )


def evaluate_status(
    rec: BillRecord,
    threshold: float = CONFIDENCE_THRESHOLD,
) -> BillRecord:
    """Return ``rec`` with its Needs_Review state reconciled to its confidences.

    When any stored Confidence_Score falls below ``threshold``, the returned
    record carries Status ``needs_review`` and records every offending field on
    ``low_confidence_fields`` (Requirement 13.1). Otherwise the record's Status is
    left as-is and ``low_confidence_fields`` is cleared.

    The record is never mutated in place — a new one is produced with
    :func:`dataclasses.replace`. When the record is still ``processing`` the
    status is set directly (no Status change has yet been externally observed, so
    no Audit_Log entry is warranted); when a genuine Status change is required
    from another state it is routed through :func:`core.status.transition`, the
    only function permitted to change a Bill_Record's status. If that transition
    is not legal, the offending fields are still recorded without forcing an
    illegal status change.
    """
    offending = low_confidence_fields(rec.field_confidences, threshold)

    if not offending:
        # No low-confidence fields: leave Status as-is, drop any stale record.
        return replace(rec, low_confidence_fields=())

    # Already in review: just refresh the recorded fields, no status change.
    if rec.status == Status.NEEDS_REVIEW:
        return replace(rec, low_confidence_fields=offending)

    # Still mid-pipeline: set the status directly (Requirement 13.1); no audit
    # entry is needed for a record that has not yet reached a settled Status.
    if rec.status == Status.PROCESSING:
        return replace(
            rec,
            status=Status.NEEDS_REVIEW,
            low_confidence_fields=offending,
        )

    # A settled record needs a real Status change: route through the transition
    # table so the change is legal and auditable.
    if can_transition(rec.status, Status.NEEDS_REVIEW):
        moved, _entry = transition(
            rec, Status.NEEDS_REVIEW, reason="low_confidence", actor="system"
        )
        return replace(moved, low_confidence_fields=offending)

    # The transition table forbids moving this Status into review; still record
    # the offending fields so the information is not lost.
    return replace(rec, low_confidence_fields=offending)


def is_review_resolved(rec: BillRecord) -> bool:
    """Return whether every recorded low-confidence field now has a Correction.

    This is the precondition for confirming a Bill_Record out of review: it is
    ``True`` exactly when a Correction exists for every field in
    ``low_confidence_fields`` (Requirement 13.4). A record with no recorded
    low-confidence fields is vacuously resolved.
    """
    return all(field in rec.corrections for field in rec.low_confidence_fields)
