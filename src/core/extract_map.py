"""Pure interpretation of an Amazon Textract ``AnalyzeExpense`` payload.

The adapter (``adapters/textract.py``) makes the one paid API call and hands the
raw response dictionary here; :func:`map_expense_document` holds *all* of the
interpretation logic so the messy part of Textract mapping is unit-testable from
recorded JSON fixtures with no AWS access at all (design.md,
"Extraction_Service").

Per design.md ("Module boundaries") this module imports only the standard
library and other ``core`` modules — never ``boto3`` or ``botocore``. Money is
parsed exclusively through :func:`core.money.parse_to_minor`; no ``float`` ever
touches a monetary value (Requirement 3.5).

Return shape
------------
The design sketch writes the signature as ``-> ExtractedFields`` for brevity,
but ``ExtractedFields`` deliberately carries no Confidence_Scores — a
Bill_Record stores them separately in ``field_confidences`` (see
``core.models.BillRecord``), and the extraction handler needs both the fields
*and* their per-field confidences plus the ``amount_not_found`` signal
(design.md task 10.3). This module therefore returns a small companion
:class:`MappedDocument` bundling all three. That keeps :func:`map_expense_document`
a total, pure function whose entire output is inspectable.

Validates: Requirements 3.1 (store returned values as Extracted_Fields with a
Confidence_Score per stored field), 3.2 (classify document_type), 3.3/3.4 (field
aliasing per document_type), 3.5 (money as Amount_Minor, never float), 3.6
(missing currency → default with confidence 0.0), 3.7 (no monetary total →
``amount_not_found``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Mapping

from core.models import DocumentType, ExtractedFields, LineItem
from core.money import parse_to_minor

#: A recorded Textract ``AnalyzeExpense`` response — a plain JSON structure. Kept
#: as a light alias so callers and fixtures need not import any AWS type.
TextractExpenseDoc = Mapping[str, Any]

#: The reason recorded on a Bill_Record when no monetary total could be read
#: (Requirement 3.7). The handler uses this to drive the record into
#: ``needs_review``.
AMOUNT_NOT_FOUND = "amount_not_found"

#: Summary-field types (beyond ``ACCOUNT_NUMBER``) whose presence signals a
#: statement rather than a bill (design.md: ``PREVIOUS_BALANCE``/``PAYMENT``
#: fields). Recorded payloads may surface payment balances under any of these.
_STATEMENT_BALANCE_TYPES: frozenset[str] = frozenset(
    {"PREVIOUS_BALANCE", "PRIOR_BALANCE", "PAYMENT", "PAYMENTS", "AMOUNT_PAID"}
)

#: Date formats accepted from a Textract ``ValueDetection`` text, tried in order.
#: Textract returns the detected string verbatim, so several regional forms must
#: be tolerated; the first successful parse wins.
_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%m-%d-%Y",
    "%d-%m-%Y",
    "%b %d, %Y",
    "%d %b %Y",
    "%B %d, %Y",
    "%d %B %Y",
    "%m/%d/%y",
    "%d/%m/%y",
)


@dataclass(frozen=True)
class MappedDocument:
    """The complete pure result of mapping one ``AnalyzeExpense`` payload.

    ``fields`` holds the machine-extracted values; ``field_confidences`` maps each
    populated ``ExtractedFields`` attribute name to its Textract Confidence_Score
    normalized to ``0.0``–``1.0`` (Requirement 3.1); ``reason`` is
    :data:`AMOUNT_NOT_FOUND` when the document carried no monetary total and
    ``None`` otherwise (Requirement 3.7).
    """

    fields: ExtractedFields
    field_confidences: Mapping[str, float]
    reason: str | None = None


def map_expense_document(
    doc: TextractExpenseDoc,
    default_currency: str,
) -> MappedDocument:
    """Interpret a recorded Textract ``AnalyzeExpense`` payload into fields.

    Pure and deterministic over ``doc``: the same payload and ``default_currency``
    always yield the same :class:`MappedDocument`, which is what makes re-running
    extraction over identical bytes store identical values (Requirement 2.4).

    * ``document_type`` is classified as ``bill``/``statement``/``receipt`` from
      the presence of summary fields (Requirement 3.2, see :func:`_classify`).
    * Summary fields are aliased onto ``ExtractedFields``: ``VENDOR_NAME`` →
      ``biller_name``, ``INVOICE_RECEIPT_ID`` → ``bill_number``,
      ``SERVICE_START_DATE``/``SERVICE_END_DATE`` → billing period,
      ``INVOICE_RECEIPT_DATE`` → ``purchase_date``, ``DUE_DATE`` → ``due_date``,
      ``AMOUNT_DUE`` → ``amount_due``, ``TOTAL`` → ``total_amount`` (3.3, 3.4).
      The effective :pyattr:`ExtractedFields.amount_minor` then selects the right
      one per document_type.
    * Every monetary value is parsed with :func:`core.money.parse_to_minor` under
      the resolved currency's exponent — never through ``float`` (3.5).
    * When the document carries no currency code, ``default_currency`` is stored
      with a currency Confidence_Score of ``0.0`` (3.6).
    * When neither ``AMOUNT_DUE`` nor ``TOTAL`` is present, ``reason`` is set to
      :data:`AMOUNT_NOT_FOUND` and both amounts are left ``None`` (3.7).
    """
    by_type = _index_summary_fields(doc)
    document_type = _classify(by_type)
    confidences: dict[str, float] = {}

    biller_field = by_type.get("VENDOR_NAME")
    biller_name = _text(biller_field)
    if biller_name is not None:
        confidences["biller_name"] = _confidence(biller_field)

    bill_number_field = by_type.get("INVOICE_RECEIPT_ID")
    bill_number = _text(bill_number_field)
    if bill_number is not None:
        confidences["bill_number"] = _confidence(bill_number_field)

    start_field = by_type.get("SERVICE_START_DATE")
    billing_period_start = _date(start_field)
    if billing_period_start is not None:
        confidences["billing_period_start"] = _confidence(start_field)

    end_field = by_type.get("SERVICE_END_DATE")
    billing_period_end = _date(end_field)
    if billing_period_end is not None:
        confidences["billing_period_end"] = _confidence(end_field)

    due_field = by_type.get("DUE_DATE")
    due_date = _date(due_field)
    if due_date is not None:
        confidences["due_date"] = _confidence(due_field)

    purchase_field = by_type.get("INVOICE_RECEIPT_DATE")
    purchase_date = _date(purchase_field)
    if purchase_date is not None:
        confidences["purchase_date"] = _confidence(purchase_field)

    # Resolve the currency once, from the monetary fields, before parsing amounts
    # so the correct minor-unit exponent is applied (Requirements 3.5, 3.6).
    amount_due_field = by_type.get("AMOUNT_DUE")
    total_field = by_type.get("TOTAL")
    currency, currency_confidence = _resolve_currency(
        amount_due_field, total_field, default_currency
    )
    confidences["currency"] = currency_confidence

    amount_due = _money(amount_due_field, currency)
    if amount_due is not None:
        confidences["amount_due"] = _confidence(amount_due_field)

    total_amount = _money(total_field, currency)
    if total_amount is not None:
        confidences["total_amount"] = _confidence(total_field)

    line_items = _line_items(doc, currency)

    fields = ExtractedFields(
        document_type=document_type,
        biller_name=biller_name,
        bill_number=bill_number,
        billing_period_start=billing_period_start,
        billing_period_end=billing_period_end,
        due_date=due_date,
        purchase_date=purchase_date,
        amount_due=amount_due,
        total_amount=total_amount,
        currency=currency,
        paid_flag=None,
        line_items=line_items,
    )

    # No monetary total anywhere → Needs_Review, reason amount_not_found (3.7).
    reason = AMOUNT_NOT_FOUND if fields.amount_minor is None else None

    return MappedDocument(
        fields=fields, field_confidences=confidences, reason=reason
    )


# ---------------------------------------------------------------------------
# Classification (Requirement 3.2)
# ---------------------------------------------------------------------------


def _classify(by_type: Mapping[str, Any]) -> DocumentType:
    """Classify the document from summary-field presence (Requirement 3.2).

    The statement signature is checked first because it is the most specific: a
    statement (``ACCOUNT_NUMBER`` plus a ``PREVIOUS_BALANCE``/``PAYMENT`` field)
    also typically carries a date and a due date and would otherwise be caught by
    the broader bill rule. A ``bill`` is an ``INVOICE_RECEIPT_DATE`` together with
    a ``DUE_DATE`` or a billing period; anything else is a ``receipt``.
    """
    if "ACCOUNT_NUMBER" in by_type and any(
        t in by_type for t in _STATEMENT_BALANCE_TYPES
    ):
        return DocumentType.STATEMENT

    has_billing_period = (
        "SERVICE_START_DATE" in by_type or "SERVICE_END_DATE" in by_type
    )
    if "INVOICE_RECEIPT_DATE" in by_type and (
        "DUE_DATE" in by_type or has_billing_period
    ):
        return DocumentType.BILL

    return DocumentType.RECEIPT


# ---------------------------------------------------------------------------
# Summary-field access helpers
# ---------------------------------------------------------------------------


def _index_summary_fields(doc: TextractExpenseDoc) -> dict[str, Any]:
    """Index every summary field across all ``ExpenseDocuments`` by its type.

    The first occurrence of each ``Type.Text`` (upper-cased) wins, so a repeated
    field type resolves deterministically. Missing/oddly-shaped keys are ignored,
    keeping this total over any payload.
    """
    result: dict[str, Any] = {}
    for expense_doc in _as_list(doc.get("ExpenseDocuments")):
        if not isinstance(expense_doc, Mapping):
            continue
        for field in _as_list(expense_doc.get("SummaryFields")):
            name = _type_name(field)
            if name is not None and name not in result:
                result[name] = field
    return result


def _type_name(field: Any) -> str | None:
    """Return the upper-cased ``Type.Text`` of an expense field, or ``None``."""
    if not isinstance(field, Mapping):
        return None
    type_block = field.get("Type")
    if not isinstance(type_block, Mapping):
        return None
    text = type_block.get("Text")
    if text is None:
        return None
    return str(text).strip().upper() or None


def _text(field: Any) -> str | None:
    """Return the trimmed ``ValueDetection.Text`` of a field, or ``None``."""
    if not isinstance(field, Mapping):
        return None
    value = field.get("ValueDetection")
    if not isinstance(value, Mapping):
        return None
    text = value.get("Text")
    if text is None:
        return None
    stripped = str(text).strip()
    return stripped or None


def _confidence(field: Any) -> float:
    """Return a field's Confidence_Score normalized to ``0.0``–``1.0``.

    Prefers the ``ValueDetection`` confidence (the value actually stored); falls
    back to the ``Type`` block confidence, then ``0.0`` (Requirement 3.1).
    """
    if not isinstance(field, Mapping):
        return 0.0
    value = field.get("ValueDetection")
    if isinstance(value, Mapping) and value.get("Confidence") is not None:
        return _normalize_confidence(value.get("Confidence"))
    type_block = field.get("Type")
    if isinstance(type_block, Mapping):
        return _normalize_confidence(type_block.get("Confidence"))
    return 0.0


def _normalize_confidence(raw: Any) -> float:
    """Normalize a Textract confidence (reported ``0``–``100``) to ``0.0``–``1.0``.

    Anything unparseable becomes ``0.0``; values outside the range are clamped so
    the result is always a valid Confidence_Score.
    """
    if raw is None:
        return 0.0
    try:
        value = float(raw) / 100.0
    except (TypeError, ValueError):
        return 0.0
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _date(field: Any) -> date | None:
    """Parse a field's detected text into a ``date``, or ``None`` if unreadable."""
    text = _text(field)
    if text is None:
        return None
    return _parse_date(text)


def _parse_date(text: str) -> date | None:
    """Parse ``text`` against the accepted date formats; ``None`` if none match."""
    cleaned = text.strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _resolve_currency(
    amount_due_field: Any,
    total_field: Any,
    default_currency: str,
) -> tuple[str, float]:
    """Resolve the document currency and its Confidence_Score.

    Reads the ``Currency.Code`` off the ``AMOUNT_DUE`` field first, then
    ``TOTAL``. When neither carries a code, falls back to ``default_currency``
    with confidence ``0.0`` (Requirement 3.6).
    """
    for field in (amount_due_field, total_field):
        if not isinstance(field, Mapping):
            continue
        currency = field.get("Currency")
        if isinstance(currency, Mapping):
            code = currency.get("Code")
            if code:
                return (
                    str(code).strip().upper(),
                    _normalize_confidence(currency.get("Confidence")),
                )
    return default_currency, 0.0


def _money(field: Any, currency: str) -> int | None:
    """Parse a monetary field to integer Amount_Minor, or ``None`` if absent.

    Parsing goes through :func:`core.money.parse_to_minor` — never ``float``
    (Requirement 3.5).
    """
    text = _text(field)
    if text is None:
        return None
    return parse_to_minor(text, currency)


# ---------------------------------------------------------------------------
# Line items
# ---------------------------------------------------------------------------


def _line_items(doc: TextractExpenseDoc, doc_currency: str) -> tuple[LineItem, ...]:
    """Extract itemized line items from the payload's ``LineItemGroups``.

    Each line item needs at least a description (``ITEM``/``EXPENSE_ROW``) to be
    kept; monetary columns are parsed under the line's own currency when present,
    otherwise the document currency. Amounts go through
    :func:`core.money.parse_to_minor`, never ``float`` (Requirement 3.5).
    """
    items: list[LineItem] = []
    for expense_doc in _as_list(doc.get("ExpenseDocuments")):
        if not isinstance(expense_doc, Mapping):
            continue
        for group in _as_list(expense_doc.get("LineItemGroups")):
            if not isinstance(group, Mapping):
                continue
            for line_item in _as_list(group.get("LineItems")):
                mapped = _map_line_item(line_item, doc_currency)
                if mapped is not None:
                    items.append(mapped)
    return tuple(items)


def _map_line_item(line_item: Any, doc_currency: str) -> LineItem | None:
    """Map one Textract line item to a :class:`LineItem`, or ``None`` to skip."""
    if not isinstance(line_item, Mapping):
        return None

    by_type: dict[str, Any] = {}
    for field in _as_list(line_item.get("LineItemExpenseFields")):
        name = _type_name(field)
        if name is not None and name not in by_type:
            by_type[name] = field

    description = _text(by_type.get("ITEM")) or _text(by_type.get("EXPENSE_ROW"))
    if description is None:
        return None

    price_field = by_type.get("PRICE")
    currency, _ = _resolve_currency(price_field, None, doc_currency)

    return LineItem(
        description=description,
        quantity=_quantity(by_type.get("QUANTITY")),
        unit_price_minor=_money(by_type.get("UNIT_PRICE"), currency),
        amount_minor=_money(price_field, currency),
        currency=currency,
    )


def _quantity(field: Any) -> int | None:
    """Parse a line-item quantity to ``int``, tolerating ``"2"`` and ``"2.0"``."""
    text = _text(field)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        # A trailing ".0" style quantity; truncation is acceptable for a count.
        return int(float(text))
    except ValueError:
        return None


def _as_list(value: Any) -> list[Any]:
    """Return ``value`` as a list, treating ``None`` and non-lists as empty."""
    if isinstance(value, list):
        return value
    return []
