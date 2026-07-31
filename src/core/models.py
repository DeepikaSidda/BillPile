"""Core domain models for the receipt-to-spreadsheet feature.

Frozen dataclasses, enums, and constants shared across the pure ``core`` layer.
Everything here is immutable and free of I/O, so it can be constructed and
compared in memory by the unit and property-based tests. Per design.md ("Module
boundaries"), this module imports only the standard library — never ``boto3`` or
``botocore``.

Validates: Requirements 4.1 (Category is one member of a fixed domain), 5.7 (the
Month_Assigner records which rule produced an assignment), 13.1 (the
Confidence_Threshold is 0.80), 20.3 (a User owns and is scoped to their own
records).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import Enum
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Default IANA time zone for a User when User_Settings does not override it.
DEFAULT_TIME_ZONE: str = "Asia/Kolkata"

#: Any stored Confidence_Score strictly below this value drives a Bill_Record
#: into Status ``needs_review`` (Requirement 13.1, glossary Confidence_Threshold).
CONFIDENCE_THRESHOLD: float = 0.80

#: Default Increase_Threshold, in percent, above which a Category_Delta or a
#: recurring-biller increase is flagged (glossary Increase_Threshold).
DEFAULT_INCREASE_THRESHOLD_PCT: int = 25


# ---------------------------------------------------------------------------
# Category domain
# ---------------------------------------------------------------------------

#: A Category is any member of the closed Category_Domain. Kept as a plain ``str``
#: alias rather than an enum so that Textract/Bedrock string handling and CSV
#: rendering stay trivial; membership is enforced by ``core.categorize`` clamping
#: unknown labels to ``"Other"`` (Requirement 4.2).
Category = str

#: The fixed 15-member Category_Domain (glossary Category_Domain). Frozen so it
#: cannot be mutated at runtime.
CATEGORY_DOMAIN: frozenset[Category] = frozenset(
    {
        "Rent",
        "Electricity",
        "Water",
        "Gas",
        "Internet",
        "Mobile",
        "Insurance",
        "Subscriptions",
        "Groceries",
        "Dining",
        "Travel",
        "Fuel",
        "Healthcare",
        "Education",
        "Other",
    }
)

#: The Category assigned whenever a model returns an out-of-domain or unusable
#: label (Requirement 4.2).
DEFAULT_CATEGORY: Category = "Other"


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class Status(str, Enum):
    """Lifecycle Status of a Bill_Record (glossary Status).

    Subclasses ``str`` so values serialize directly to DynamoDB / CSV and
    compare equal to their string form.
    """

    PROCESSING = "processing"
    CONFIRMED = "confirmed"
    NEEDS_REVIEW = "needs_review"
    SUSPECTED_DUPLICATE = "suspected_duplicate"
    FAILED = "failed"
    DELETED = "deleted"


class MonthRule(str, Enum):
    """The rule the Month_Assigner used to derive an Expense_Month.

    The cascade order in design.md is: ``CORRECTION`` (a direct Expense_Month
    correction), ``BILLING_PERIOD_END``, ``PURCHASE_DATE_FOR_BILL``,
    ``PURCHASE_DATE``, then ``UPLOAD_DATE`` as the total-function fallback
    (Requirements 5.2–5.5, 14.5). The chosen rule is stored on the Bill_Record
    (Requirement 5.7).
    """

    CORRECTION = "CORRECTION"
    BILLING_PERIOD_END = "BILLING_PERIOD_END"
    PURCHASE_DATE_FOR_BILL = "PURCHASE_DATE_FOR_BILL"
    PURCHASE_DATE = "PURCHASE_DATE"
    UPLOAD_DATE = "UPLOAD_DATE"


class DocumentType(str, Enum):
    """Classification of an uploaded document (Requirement 3.2)."""

    BILL = "bill"
    STATEMENT = "statement"
    RECEIPT = "receipt"


# ---------------------------------------------------------------------------
# Extracted fields
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LineItem:
    """One line item read from a Bill's itemized section.

    Only ``description`` is always present; the amount is an integer count of the
    currency's minor units when Textract reported one (glossary Amount_Minor).
    """

    description: str
    quantity: int | None = None
    unit_price_minor: int | None = None
    amount_minor: int | None = None
    currency: str | None = None


@dataclass(frozen=True)
class ExtractedFields:
    """The field values read from a Bill (glossary Extracted_Fields).

    Dates are ``datetime.date``; monetary values are integer Amount_Minor plus an
    ISO 4217 ``currency`` (Requirement 3.5). ``amount_due`` applies to
    ``bill``/``statement`` documents and ``total_amount`` to ``receipt``
    documents (Requirements 3.3, 3.4). Any field may be ``None`` when the
    document did not carry it.
    """

    document_type: DocumentType
    biller_name: str | None = None
    bill_number: str | None = None
    billing_period_start: date | None = None
    billing_period_end: date | None = None
    due_date: date | None = None
    purchase_date: date | None = None
    amount_due: int | None = None
    total_amount: int | None = None
    currency: str | None = None
    paid_flag: bool | None = None
    line_items: tuple[LineItem, ...] = ()

    @property
    def amount_minor(self) -> int | None:
        """The effective Amount_Minor of the document.

        ``amount_due`` is preferred for bills and statements; ``total_amount`` is
        the receipt total and the fallback. Returns ``None`` when neither is
        present (Requirement 3.7, ``amount_not_found``).
        """
        if self.document_type in (DocumentType.BILL, DocumentType.STATEMENT):
            return self.amount_due if self.amount_due is not None else self.total_amount
        return self.total_amount if self.total_amount is not None else self.amount_due


# ---------------------------------------------------------------------------
# User settings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserSettings:
    """Per-User configuration (glossary User_Settings).

    ``reporting_currencies`` is ordered; the first entry is the default currency
    used when a document carries none (Requirement 3.6).
    """

    user_id: str
    time_zone: str = DEFAULT_TIME_ZONE
    reporting_currencies: tuple[str, ...] = ("INR",)
    notification_email: str | None = None
    increase_threshold_pct: int = DEFAULT_INCREASE_THRESHOLD_PCT

    @property
    def default_currency(self) -> str:
        """The first Reporting_Currency, used when a document has no currency."""
        return self.reporting_currencies[0]


# ---------------------------------------------------------------------------
# Month assignment
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MonthAssignment:
    """The result of the Month_Assigner for one Bill_Record.

    ``month`` is a ``YYYY-MM`` string in the User_Time_Zone; ``rule`` records
    which cascade branch produced it (Requirement 5.7); ``reason`` carries
    ``month_from_upload_date`` on the fallback branch (Requirement 5.5).
    """

    month: str
    rule: MonthRule
    reason: str | None = None


# ---------------------------------------------------------------------------
# Bill record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BillRecord:
    """The stored structured representation of one Bill (glossary Bill_Record).

    ``fields`` holds the machine-extracted values; ``corrections`` holds
    User-supplied overrides that always win on read (Requirement 14.2). The
    effective-value properties below merge the two so downstream aggregation and
    sheet rendering read one consistent view.

    Every Bill_Record is owned by exactly one ``user_id``; a User is scoped to
    their own records (Requirement 20.3).
    """

    bill_id: str
    user_id: str
    status: Status
    fields: ExtractedFields
    uploaded_at: datetime | None = None
    content_hash: str | None = None
    object_keys: tuple[str, ...] = ()
    category: Category | None = None
    category_confidence: float = 0.0
    expense_month: str | None = None
    month_rule: MonthRule | None = None
    field_confidences: Mapping[str, float] = field(default_factory=dict)
    low_confidence_fields: tuple[str, ...] = ()
    corrections: Mapping[str, Any] = field(default_factory=dict)
    anomaly_flags: tuple[str, ...] = ()
    duplicate_of: str | None = None
    reason: str | None = None
    attempts: int = 0
    late_arrival: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None

    # -- Effective values (corrections win over machine-extracted values) ----

    @property
    def biller_name(self) -> str | None:
        """The effective biller name (Correction wins; Requirement 14.2)."""
        if "biller_name" in self.corrections:
            return self.corrections["biller_name"]
        return self.fields.biller_name

    @property
    def currency(self) -> str | None:
        """The effective ISO 4217 currency code (Correction wins)."""
        if "currency" in self.corrections:
            return self.corrections["currency"]
        return self.fields.currency

    @property
    def amount_minor(self) -> int | None:
        """The effective Amount_Minor (Correction wins; Requirement 14.2)."""
        if "amount" in self.corrections:
            return self.corrections["amount"]
        return self.fields.amount_minor

    @property
    def effective_category(self) -> Category:
        """The effective Category, defaulting to ``Other`` (Requirement 4.2)."""
        if "category" in self.corrections:
            return self.corrections["category"]
        return self.category if self.category is not None else DEFAULT_CATEGORY

    @property
    def effective_date(self) -> date | None:
        """The date shown in a DETAIL row: purchase date, else billing period end."""
        if "purchase_date" in self.corrections:
            return self.corrections["purchase_date"]
        if self.fields.purchase_date is not None:
            return self.fields.purchase_date
        if "billing_period_end" in self.corrections:
            return self.corrections["billing_period_end"]
        return self.fields.billing_period_end

    def with_status(self, status: Status, *, reason: str | None = None) -> "BillRecord":
        """Return a copy carrying a new Status (and optional reason).

        Convenience for the ``core.status`` transition helper; kept here because
        it only reshapes an immutable record and performs no policy checks.
        """
        return replace(self, status=status, reason=reason)


# ---------------------------------------------------------------------------
# Ingestion outcome
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IngestOutcome:
    """The result of ingesting one uploaded object (design.md Ingestion_Service).

    ``enqueued`` is ``True`` only when every guard passed and an extraction
    message was placed on the queue (Requirement 1.6); a rejected upload carries
    a terminal ``status`` and a ``reason`` such as ``object_too_large``,
    ``unsupported_media_type``, or ``quota_exceeded``.
    """

    bill_id: str
    status: Status
    reason: str | None
    enqueued: bool


# ---------------------------------------------------------------------------
# Corrections (Requirement 14)
# ---------------------------------------------------------------------------

#: The closed set of fields a User may correct (Requirement 14.1). Any field
#: outside this set is rejected by :func:`apply_correction`. Kept frozen so it
#: cannot be widened at runtime. Note that ``category`` and ``expense_month`` are
#: Bill_Record-level fields (not members of ``ExtractedFields``); the remaining
#: keys name ``ExtractedFields`` values, with ``amount`` mapping to the
#: document's effective Amount_Minor.
CORRECTABLE_FIELDS: frozenset[str] = frozenset(
    {
        "biller_name",
        "category",
        "currency",
        "amount",
        "billing_period_start",
        "billing_period_end",
        "purchase_date",
        "due_date",
        "expense_month",
    }
)

#: The subset of Correctable fields that name attributes of ``ExtractedFields``
#: directly (``amount``, ``category``, and ``expense_month`` are handled
#: separately). Used by :func:`merge_corrections`.
_EXTRACTED_CORRECTION_KEYS: frozenset[str] = frozenset(
    {
        "biller_name",
        "currency",
        "billing_period_start",
        "billing_period_end",
        "purchase_date",
        "due_date",
    }
)


class InvalidCorrectionFieldError(ValueError):
    """Raised when a Correction targets a field outside ``CORRECTABLE_FIELDS``.

    Enforces Requirement 14.1: only ``biller_name``, ``category``, ``currency``,
    ``amount``, ``billing_period_start``, ``billing_period_end``,
    ``purchase_date``, ``due_date``, and ``expense_month`` are correctable.
    """

    def __init__(self, field_name: str) -> None:
        self.field_name = field_name
        allowed = ", ".join(sorted(CORRECTABLE_FIELDS))
        super().__init__(
            f"field {field_name!r} is not correctable; "
            f"allowed correctable fields are: {allowed}"
        )


def merge_corrections(
    machine: ExtractedFields, corrections: Mapping[str, Any]
) -> ExtractedFields:
    """Merge User Corrections over machine-extracted values (Requirements 2.4, 14.3).

    Returns a new :class:`ExtractedFields` in which every corrected field wins
    over the machine-extracted value. Because a corrected field always wins and
    extraction is deterministic over the same bytes, re-running extraction and
    re-merging produces identical values (2.4), and reprocessing a Bill_Record
    that carries a Correction retains the corrected value (14.3, Property 9).

    Only Corrections that name an ``ExtractedFields`` value are applied here:
    the six direct field keys plus ``amount`` (which maps to ``amount_due`` for
    ``bill``/``statement`` documents and ``total_amount`` for ``receipt``
    documents, so the effective :pyattr:`ExtractedFields.amount_minor` returns
    the corrected value). The Bill_Record-level ``category`` and
    ``expense_month`` Corrections are not part of ``ExtractedFields`` and are
    applied by their respective services; they are ignored here. Unknown keys
    are ignored so this stays a total function over any ``corrections`` mapping.
    """
    overrides: dict[str, Any] = {}

    for key in _EXTRACTED_CORRECTION_KEYS:
        if key in corrections:
            overrides[key] = corrections[key]

    if "amount" in corrections:
        amount = corrections["amount"]
        if machine.document_type in (DocumentType.BILL, DocumentType.STATEMENT):
            overrides["amount_due"] = amount
        else:
            overrides["total_amount"] = amount

    if not overrides:
        return machine
    return replace(machine, **overrides)


def _current_field_value(rec: "BillRecord", field_name: str) -> Any:
    """Return the effective value of ``field_name`` on ``rec`` before correction.

    Used to record the ``previous`` value in the Audit_Log (14.7). An existing
    Correction wins over the machine value, mirroring the read semantics of the
    Bill_Record effective-value properties.
    """
    if field_name in rec.corrections:
        return rec.corrections[field_name]
    if field_name == "category":
        return rec.category
    if field_name == "amount":
        return rec.fields.amount_minor
    if field_name == "expense_month":
        return rec.expense_month
    # The remaining correctable fields name ExtractedFields attributes directly.
    return getattr(rec.fields, field_name)


def apply_correction(
    rec: "BillRecord",
    field: str,
    value: Any,
    actor: str,
    now: datetime,
) -> tuple["BillRecord", Any]:
    """Store a User Correction on ``rec`` and return the new record and Audit_Log entry.

    * Rejects any ``field`` outside :data:`CORRECTABLE_FIELDS` by raising
      :class:`InvalidCorrectionFieldError` (Requirement 14.1).
    * Records the corrected value in ``corrections`` so it wins on every
      subsequent read, aggregation, and Sheet_Set generation (14.2), and is
      retained across reprocessing (14.3).
    * Clears ``field`` from ``low_confidence_fields``, since a User-supplied
      value is authoritative (supports Requirement 13.4 confirmation once every
      low-confidence field is corrected).
    * Appends the field name, the previous value, the new value, the acting
      User, and the timestamp to the Audit_Log (14.7), reusing the
      :class:`core.status.AuditEntry` shape.

    The Bill_Record is immutable, so a new record is returned via
    :func:`dataclasses.replace`; the caller (Month_Assigner, Aggregation_Engine,
    Sheet_Generator) performs any downstream recomputation (14.4–14.6, 14.8).
    """
    if field not in CORRECTABLE_FIELDS:
        raise InvalidCorrectionFieldError(field)

    # Local import avoids a module-load import cycle with ``core.status``,
    # which imports ``core.models`` at top level.
    from core.status import AuditEntry

    previous = _current_field_value(rec, field)

    new_corrections: dict[str, Any] = dict(rec.corrections)
    new_corrections[field] = value

    new_low_confidence = tuple(f for f in rec.low_confidence_fields if f != field)

    new_rec = replace(
        rec,
        corrections=new_corrections,
        low_confidence_fields=new_low_confidence,
        updated_at=now,
    )

    entry = AuditEntry(
        bill_id=rec.bill_id,
        action="correction",
        field=field,
        previous=previous,
        next=value,
        actor=actor,
        reason=None,
        at=now,
    )
    return new_rec, entry
