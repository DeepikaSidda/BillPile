"""Status state machine for the receipt-to-spreadsheet feature.

This module encodes the single source of truth for how a Bill_Record's
``Status`` may change (design.md, "Status state machine"). ``transition`` is the
**only** function permitted to change a Bill_Record's status; every mutating
handler routes through it so that no illegal transition and no un-audited status
change is possible.

Per design.md ("Module boundaries") this module imports only the standard
library and ``core.models`` — never ``boto3`` or ``botocore``.

Validates: Requirements 15.1 (delete sets Status ``deleted``), 15.5 (a second
delete leaves the record at ``deleted`` and changes nothing), 19.2 (retry-limit
reached moves to ``failed``), 19.3/19.4 (``failed`` is terminal for totals and
may be reprocessed back to ``processing``), 22.1 (every Status change appends
the previous Status, the new Status, the reason, and the timestamp to the
Audit_Log).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Mapping

from core.models import BillRecord, Status

# ---------------------------------------------------------------------------
# Transition table
# ---------------------------------------------------------------------------

#: The legal Status transitions, encoding exactly the state machine drawn in
#: design.md ("Status state machine"). Any ``(current, target)`` pair whose
#: ``target`` is absent from ``ALLOWED[current]`` is rejected by
#: ``transition``. The ``deleted -> deleted`` self-loop (15.5) is the only
#: self-loop and the only transition permitted out of ``deleted`` — a soft
#: delete is final for aggregation purposes.
ALLOWED: Mapping[Status, frozenset[Status]] = {
    Status.PROCESSING: frozenset(
        {
            Status.CONFIRMED,
            Status.NEEDS_REVIEW,
            Status.SUSPECTED_DUPLICATE,
            Status.FAILED,
        }
    ),
    Status.NEEDS_REVIEW: frozenset(
        {
            Status.CONFIRMED,
            Status.SUSPECTED_DUPLICATE,
            Status.DELETED,
        }
    ),
    Status.SUSPECTED_DUPLICATE: frozenset(
        {
            Status.CONFIRMED,
            Status.DELETED,
        }
    ),
    Status.CONFIRMED: frozenset(
        {
            Status.NEEDS_REVIEW,
            Status.SUSPECTED_DUPLICATE,
            Status.DELETED,
        }
    ),
    Status.FAILED: frozenset(
        {
            Status.PROCESSING,
            Status.DELETED,
        }
    ),
    Status.DELETED: frozenset({Status.DELETED}),
}


# ---------------------------------------------------------------------------
# Audit log entry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuditEntry:
    """One append-only Audit_Log entry recording a Status change (22.1).

    Mirrors the ``AUDIT`` item shape in design.md ("User_Settings and
    Audit_Log"): the ``field`` that changed, its ``previous`` and ``next``
    values, the ``actor`` that caused the change, the ``reason``, and the
    ``at`` timestamp. For a Status change ``field`` is always ``"status"`` and
    ``action`` is ``"status_change"``.
    """

    bill_id: str
    action: str
    field: str
    previous: str
    next: str
    actor: str
    reason: str | None
    at: datetime


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class IllegalTransitionError(ValueError):
    """Raised when a Status transition is not in the ``ALLOWED`` table."""

    def __init__(self, current: Status, target: Status) -> None:
        self.current = current
        self.target = target
        super().__init__(
            f"illegal status transition: {current.value} -> {target.value}"
        )


# ---------------------------------------------------------------------------
# Transition API
# ---------------------------------------------------------------------------


def can_transition(current: Status, target: Status) -> bool:
    """Return whether ``current -> target`` is a legal Status transition.

    A total function: any ``Status`` pair is answerable, and an unknown or
    terminal ``current`` simply has no legal targets beyond what ``ALLOWED``
    lists (``deleted`` only permits its own self-loop).
    """
    return target in ALLOWED.get(current, frozenset())


def transition(
    rec: BillRecord,
    target: Status,
    reason: str | None,
    actor: str,
) -> tuple[BillRecord, AuditEntry | None]:
    """Move ``rec`` to ``target``, returning a new record and an Audit_Log entry.

    This is the ONLY function permitted to change a Bill_Record's ``status``.

    * A legal transition returns a **new** ``BillRecord`` carrying ``target``,
      the supplied ``reason``, and a fresh ``updated_at``, paired with an
      ``AuditEntry`` recording the previous Status, the new Status, the reason,
      and the timestamp (22.1).
    * The ``deleted -> deleted`` self-loop is a no-op: the record is returned
      unchanged and the audit entry is ``None``, because a second delete must
      leave the record at ``deleted`` and every total unchanged (15.5). It is
      still callable without raising.
    * Any transition not present in ``ALLOWED`` raises
      :class:`IllegalTransitionError`.
    """
    current = rec.status

    if not can_transition(current, target):
        raise IllegalTransitionError(current, target)

    # deleted -> deleted: explicit allowed self-loop that changes nothing (15.5).
    if current == Status.DELETED and target == Status.DELETED:
        return rec, None

    now = datetime.now(timezone.utc)
    new_rec = replace(rec, status=target, reason=reason, updated_at=now)
    entry = AuditEntry(
        bill_id=rec.bill_id,
        action="status_change",
        field="status",
        previous=current.value,
        next=target.value,
        actor=actor,
        reason=reason,
        at=now,
    )
    return new_rec, entry
