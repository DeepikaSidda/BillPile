"""Biller normalization and Duplicate_Key handling for receipt-to-spreadsheet.

Duplicate detection within a month (Requirement 6) rests on the Duplicate_Key:
the tuple ``(normalized biller_name, billing_period_start, billing_period_end,
currency, Amount_Minor)`` of a Bill_Record (glossary Duplicate_Key). Two
Included Bill_Records of the same User sharing a Duplicate_Key are the same Bill
uploaded twice, so the later one is marked ``suspected_duplicate`` and excluded
from totals (Requirements 6.1, 6.2).

Biller names are compared after trimming whitespace, collapsing internal
whitespace to single spaces, and lower-casing (Requirement 6.3), so
``" ACME  Power "`` and ``"acme power"`` collide.

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore`` — it depends only on the standard library (``hashlib``,
``dataclasses``, ``enum``, ``re``).

Validates: Requirements 2.1 (idempotent claim), 6.1 (Duplicate_Key match), 6.3
(biller normalization).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import NamedTuple

from .models import BillRecord

# Any run of Unicode whitespace collapses to a single ASCII space.
_WHITESPACE = re.compile(r"\s+")

# Field separator used when joining Duplicate_Key parts into a canonical string
# before hashing. The ASCII unit separator (0x1f) never appears in a biller
# name, currency code, ISO date, or integer, so the join is unambiguous.
_SEP = "\x1f"


# ---------------------------------------------------------------------------
# Biller normalization (Requirement 6.3)
# ---------------------------------------------------------------------------


def normalize_biller(name: str | None) -> str:
    """Normalize a biller name for Duplicate_Key comparison (Requirement 6.3).

    Trims leading and trailing whitespace, collapses every run of internal
    whitespace to a single space, and lower-cases the result. A missing name
    normalizes to the empty string so records without a biller can still be
    compared consistently.

    ``normalize_biller("  ACME   Power \\n Co ")`` -> ``"acme power co"``.
    """
    if name is None:
        return ""
    collapsed = _WHITESPACE.sub(" ", name).strip()
    # ``casefold`` is the aggressive, locale-independent lower-casing intended
    # for caseless matching (e.g. it folds the German 'ß' to 'ss').
    return collapsed.casefold()


# ---------------------------------------------------------------------------
# Duplicate_Key (glossary Duplicate_Key)
# ---------------------------------------------------------------------------


class DuplicateKey(NamedTuple):
    """The Duplicate_Key tuple of a Bill_Record (glossary Duplicate_Key).

    A ``NamedTuple`` so it is hashable, compares by value, and still behaves as
    the plain 5-tuple the design describes. ``billing_period_start`` and
    ``billing_period_end`` are ``None`` when the document carried no period;
    ``currency`` and ``amount_minor`` are ``None`` when not yet extracted.
    """

    biller: str
    billing_period_start: date | None
    billing_period_end: date | None
    currency: str | None
    amount_minor: int | None


def _effective_period_start(rec: BillRecord) -> date | None:
    """Effective billing_period_start, with a Correction winning (Req 14.2)."""
    if "billing_period_start" in rec.corrections:
        return rec.corrections["billing_period_start"]
    return rec.fields.billing_period_start


def _effective_period_end(rec: BillRecord) -> date | None:
    """Effective billing_period_end, with a Correction winning (Req 14.2)."""
    if "billing_period_end" in rec.corrections:
        return rec.corrections["billing_period_end"]
    return rec.fields.billing_period_end


def duplicate_key(rec: BillRecord) -> DuplicateKey:
    """Return the Duplicate_Key of ``rec`` (glossary Duplicate_Key).

    Every component is taken as an *effective* value: a stored Correction wins
    over the machine-extracted field (Requirement 14.2), so correcting a
    biller, currency, amount, or billing period re-targets duplicate detection
    exactly as a fresh extraction would. The biller name is normalized per
    Requirement 6.3.
    """
    return DuplicateKey(
        biller=normalize_biller(rec.biller_name),
        billing_period_start=_effective_period_start(rec),
        billing_period_end=_effective_period_end(rec),
        currency=rec.currency,
        amount_minor=rec.amount_minor,
    )


def _canonical_part(value: object) -> str:
    """Render one Duplicate_Key component as a canonical, unambiguous string."""
    if value is None:
        return ""
    if isinstance(value, date):
        # ISO 8601 (``YYYY-MM-DD``) is fixed-width and unambiguous.
        return value.isoformat()
    return str(value)


def duplicate_key_hash(key: DuplicateKey) -> str:
    """Return the SHA-256 hex digest of a canonical join of ``key``.

    The parts are joined with the ASCII unit separator so distinct tuples can
    never produce the same string, then hashed. The digest is stable across
    processes and is what the repository stores as the ``DUP#{dup_hash}`` claim
    item (design.md, DynamoDB single-table design; Requirement 6.1).
    """
    canonical = _SEP.join(_canonical_part(part) for part in key)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Conditional-claim decision (Requirements 2.1, 6.1)
# ---------------------------------------------------------------------------


class ClaimDecision(str, Enum):
    """Outcome kind of a conditional Duplicate_Key claim."""

    #: The candidate Bill_Record now owns the Duplicate_Key.
    CLAIMED = "CLAIMED"
    #: The Duplicate_Key is already owned; the candidate is a suspected duplicate.
    DUPLICATE = "DUPLICATE"


@dataclass(frozen=True)
class ClaimOutcome:
    """The pure result of attempting to claim a Duplicate_Key.

    ``decision`` is ``CLAIMED`` when the candidate takes ownership of the key,
    or ``DUPLICATE`` when an existing Included Bill_Record already owns it. In
    the ``DUPLICATE`` case ``duplicate_of`` carries that owning Bill_Record's
    identifier, which the later record stores so it can be resolved later
    (Requirements 6.1, 6.4, 6.5). ``duplicate_of`` is ``None`` when claimed.
    """

    decision: ClaimDecision
    duplicate_of: str | None = None


#: Singleton outcome for a successful claim.
CLAIMED: ClaimOutcome = ClaimOutcome(ClaimDecision.CLAIMED)


def DUPLICATE_OF(bill_id: str) -> ClaimOutcome:
    """Build the ``DUPLICATE`` outcome pointing at the owning ``bill_id``."""
    return ClaimOutcome(ClaimDecision.DUPLICATE, duplicate_of=bill_id)


def claim_outcome(existing_owner: str | None, candidate: str) -> ClaimOutcome:
    """Model the conditional Duplicate_Key claim as a pure decision.

    This mirrors the atomic conditional ``PutItem`` on the ``DUP#{dup_hash}``
    item in the repository, without any I/O:

    - ``existing_owner is None`` — the key is unowned, so the ``candidate``
      claims it and the write succeeds: returns :data:`CLAIMED`.
    - ``existing_owner == candidate`` — the same Bill_Record re-claiming its own
      key under a redelivered event; this is a no-op that keeps the claim and
      leaves totals unchanged (Requirements 2.1, 2.3): returns :data:`CLAIMED`.
    - otherwise — a different Included Bill_Record already owns the key, so the
      ``candidate`` is a suspected duplicate of it (Requirement 6.1): returns
      ``DUPLICATE_OF(existing_owner)``.
    """
    if existing_owner is None or existing_owner == candidate:
        return CLAIMED
    return DUPLICATE_OF(existing_owner)
