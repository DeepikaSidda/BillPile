"""Sheet_Generator: the ordered rows of the Consolidated_Sheet (Requirements 7, 8).

This module holds the *pure, total* row-ordering half of the Sheet_Generator.
:func:`sheet_rows` walks a User's Bill_Records and the :class:`AggregateSet`
computed from them and produces the exact, deterministic sequence of
:class:`SheetRow` values that the CSV writer (task 6.2) later serializes. No I/O,
no clock, and no locale collation ever appear here — every ordering decision is
an explicit key tuple of strings and integers, so the output is identical across
platforms and independent of the order records were uploaded in (Requirement
8.10, Property 12).

The emission order (Requirement 8) is, top to bottom:

1. For each Expense_Month in ascending ``YYYY-MM`` order (8.2), a section of:
   * ``DETAIL`` rows — one per Included Bill_Record in that month, ordered by
     ascending Category, then ascending effective date, then ascending
     ``bill_id`` (7.2, 8.3, 8.4). ``needs_review`` records are Included and so
     appear here with ``status = needs_review`` (13.2).
   * ``CATEGORY_TOTAL`` rows — one per ``(month, category, currency)`` subtotal,
     ordered by ascending Category, then ascending currency (7.4, 8.3, 8.5).
   * ``CATEGORY_DELTA`` rows — same ordering, the absolute month-over-month
     change in the ``amount`` column and the percentage change in the ``note``
     column (8.3, 8.5, 10.6).
   * ``MONTH_TOTAL`` rows — one per ``(month, currency)`` total, ordered by
     ascending currency (7.3, 8.3).
2. ``GRAND_TOTAL`` rows after the last month section, one per currency, ordered
   by ascending currency (7.5, 8.6).
3. A ``NEEDS_REVIEW`` section, then a ``SUSPECTED_DUPLICATE`` section, each
   ordered by ascending Expense_Month then ascending ``bill_id`` (8.7). A
   suspected-duplicate record appears **only** in its trailing section and never
   as a ``DETAIL`` row, so it can never be counted in a total (6.6, 7.1).

Amounts are rendered by :func:`core.money.format_minor` using the minor-unit
exponent of each row's own currency (8.8). CSV quoting, ``\\r\\n`` line endings,
parsing, and the totals cross-check are task 6.2.

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore`` — it depends only on the standard library and other ``core``
modules.

Validates: Requirements 6.6, 7.1, 7.2, 7.3, 7.4, 7.5, 8.2, 8.3, 8.4, 8.5, 8.6,
8.7, 10.6, 13.2.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal, Mapping, Sequence

from core.aggregate import AggregateSet, CategoryDelta
from core.models import BillRecord, Status
from core.money import format_minor, parse_to_minor

#: The record_type values a :class:`SheetRow` may carry, in the order the
#: Consolidated_Sheet emits their sections.
RecordType = Literal[
    "DETAIL",
    "CATEGORY_TOTAL",
    "CATEGORY_DELTA",
    "MONTH_TOTAL",
    "GRAND_TOTAL",
    "NEEDS_REVIEW",
    "SUSPECTED_DUPLICATE",
]


@dataclass(frozen=True)
class SheetRow:
    """One row of the Consolidated_Sheet, in the nine-column header order.

    The column order matches the literal header
    ``record_type,expense_month,date,biller,category,currency,amount,status,note``
    (Requirement 8.1). Every field is a plain string so the row maps directly to
    a CSV record; empty strings stand for columns that do not apply to a given
    ``record_type`` (for example a total row carries no ``date`` or ``biller``).

    ``amount`` is a fixed-point decimal string produced by
    :func:`core.money.format_minor` under the row's own currency (8.8); ``note``
    carries the percentage change on a ``CATEGORY_DELTA`` row (10.6) and is empty
    elsewhere.
    """

    record_type: RecordType
    expense_month: str
    date: str
    biller: str
    category: str
    currency: str
    amount: str
    status: str
    note: str


def _format_date(value: date | None) -> str:
    """Render an effective date as ``YYYY-MM-DD``; empty string when absent.

    The ISO form sorts lexicographically in chronological order, so it doubles
    as the sort key for ``DETAIL`` rows (Requirement 8.4) without a separate
    conversion.
    """
    return value.isoformat() if value is not None else ""


def _format_pct(pct: "Decimal | Literal['new'] | None") -> str:
    """Render a Category_Delta percentage for the ``note`` column (Requirement 10.6).

    A numeric one-decimal :class:`~decimal.Decimal` becomes ``"12.5%"``; the
    literal ``"new"`` (a category that had a zero preceding subtotal) is passed
    through as ``new``; ``None`` (both sides zero) renders as an empty note.
    """
    if pct is None:
        return ""
    if isinstance(pct, Decimal):
        return f"{pct}%"
    return str(pct)


def _amount_str(amount_minor: int | None, currency: str | None) -> str:
    """Render an amount under its currency, or empty string when either is absent.

    Keeps :func:`sheet_rows` total: a record missing an amount or currency (for
    example a ``suspected_duplicate`` whose extraction never found a total) still
    yields a well-formed row rather than raising.
    """
    if amount_minor is None or currency is None:
        return ""
    return format_minor(amount_minor, currency)


def _detail_like_row(rec: BillRecord, record_type: RecordType) -> SheetRow:
    """Build a record-backed row (``DETAIL`` / ``NEEDS_REVIEW`` / ``SUSPECTED_DUPLICATE``).

    All three carry the same per-record columns — Expense_Month, effective date,
    biller, Category, currency, amount, and Status (Requirement 7.2) — and differ
    only in ``record_type``. The effective-value properties on the Bill_Record
    ensure Corrections win over machine-extracted values (14.2).
    """
    currency = rec.currency or ""
    return SheetRow(
        record_type=record_type,
        expense_month=rec.expense_month or "",
        date=_format_date(rec.effective_date),
        biller=rec.biller_name or "",
        category=rec.effective_category,
        currency=currency,
        amount=_amount_str(rec.amount_minor, rec.currency),
        status=rec.status.value,
        note="",
    )


def sheet_rows(records: Sequence[BillRecord], agg: AggregateSet) -> list[SheetRow]:
    """Produce the ordered rows of the Consolidated_Sheet (Requirements 7, 8).

    The rows are returned in exactly the emission order documented at the top of
    this module. Ordering uses only explicit key tuples of strings and integers,
    never locale collation, so identical inputs yield an identical sequence
    regardless of the order ``records`` arrived in (Requirement 8.10, Property
    12). Amounts come from :func:`core.money.format_minor` under each row's own
    currency (8.8), and the numeric totals come from ``agg`` — this function
    never sums money itself.
    """
    rows: list[SheetRow] = []

    # Included records that appear as DETAIL rows, grouped by Expense_Month.
    # A suspected_duplicate is Excluded and never appears as DETAIL (6.6, 7.1);
    # only confirmed and needs_review records are Included (9.6, 13.2).
    detail_by_month: dict[str, list[BillRecord]] = {}
    for rec in records:
        if rec.status not in (Status.CONFIRMED, Status.NEEDS_REVIEW):
            continue
        if rec.expense_month is None:
            continue
        detail_by_month.setdefault(rec.expense_month, []).append(rec)

    # Every month that owns any section content: detail rows, a category
    # subtotal, a month total, or a category delta (a delta can fall on the
    # month immediately after the last observed subtotal, so deltas are folded
    # into the section-month set to guarantee every delta is emitted, 10.6).
    section_months: set[str] = set(detail_by_month)
    section_months.update(month for (month, _c, _cat) in agg.category_subtotals)
    section_months.update(month for (month, _c) in agg.month_totals)
    section_months.update(month for (month, _c, _cat) in agg.deltas)

    for month in sorted(section_months):
        # 1. DETAIL rows: ascending category, then ascending date, then ascending
        #    bill_id (a ULID, a total order that never ties) (8.4).
        details = detail_by_month.get(month, [])
        for rec in sorted(
            details,
            key=lambda r: (
                r.effective_category,
                _format_date(r.effective_date),
                r.bill_id,
            ),
        ):
            rows.append(_detail_like_row(rec, "DETAIL"))

        # 2. CATEGORY_TOTAL rows: ascending category, then ascending currency (8.5).
        cat_totals = [
            (cat, currency, amount)
            for (m, currency, cat), amount in agg.category_subtotals.items()
            if m == month
        ]
        for cat, currency, amount in sorted(cat_totals, key=lambda t: (t[0], t[1])):
            rows.append(
                SheetRow(
                    record_type="CATEGORY_TOTAL",
                    expense_month=month,
                    date="",
                    biller="",
                    category=cat,
                    currency=currency,
                    amount=format_minor(amount, currency),
                    status="",
                    note="",
                )
            )

        # 3. CATEGORY_DELTA rows: same order, absolute change in amount, percentage
        #    in note (8.5, 10.6).
        month_deltas = [
            (cat, currency, delta)
            for (m, currency, cat), delta in agg.deltas.items()
            if m == month
        ]
        for cat, currency, delta in sorted(
            month_deltas, key=lambda t: (t[0], t[1])
        ):
            rows.append(_category_delta_row(month, cat, currency, delta))

        # 4. MONTH_TOTAL rows: ascending currency (8.3).
        month_totals = [
            (currency, amount)
            for (m, currency), amount in agg.month_totals.items()
            if m == month
        ]
        for currency, amount in sorted(month_totals, key=lambda t: t[0]):
            rows.append(
                SheetRow(
                    record_type="MONTH_TOTAL",
                    expense_month=month,
                    date="",
                    biller="",
                    category="",
                    currency=currency,
                    amount=format_minor(amount, currency),
                    status="",
                    note="",
                )
            )

    # 5. GRAND_TOTAL rows after the last month section, ascending currency (8.6).
    for currency in sorted(agg.grand_totals):
        rows.append(
            SheetRow(
                record_type="GRAND_TOTAL",
                expense_month="",
                date="",
                biller="",
                category="",
                currency=currency,
                amount=format_minor(agg.grand_totals[currency], currency),
                status="",
                note="",
            )
        )

    # 6. NEEDS_REVIEW section, then SUSPECTED_DUPLICATE section, each ascending
    #    Expense_Month then ascending bill_id (8.7).
    rows.extend(_status_section(records, Status.NEEDS_REVIEW, "NEEDS_REVIEW"))
    rows.extend(
        _status_section(records, Status.SUSPECTED_DUPLICATE, "SUSPECTED_DUPLICATE")
    )

    return rows


def _category_delta_row(
    month: str, category: str, currency: str, delta: CategoryDelta
) -> SheetRow:
    """Build one ``CATEGORY_DELTA`` row (Requirements 10.6, 8.5).

    The ``amount`` column carries the absolute (signed) month-over-month change
    rendered under the row currency, and the ``note`` column carries the
    percentage change (a one-decimal value, ``new``, or empty).
    """
    return SheetRow(
        record_type="CATEGORY_DELTA",
        expense_month=month,
        date="",
        biller="",
        category=category,
        currency=currency,
        amount=format_minor(delta.delta_minor, currency),
        status="",
        note=_format_pct(delta.pct),
    )


def _status_section(
    records: Sequence[BillRecord], status: Status, record_type: RecordType
) -> list[SheetRow]:
    """Emit a trailing section of records with ``status``, ordered by (month, bill_id).

    Serves the ``NEEDS_REVIEW`` and ``SUSPECTED_DUPLICATE`` sections (8.7). Rows
    are ordered by ascending Expense_Month (empty last-resort key for a record
    without one) then ascending ``bill_id``.
    """
    matching = [rec for rec in records if rec.status == status]
    matching.sort(key=lambda r: (r.expense_month or "", r.bill_id))
    return [_detail_like_row(rec, record_type) for rec in matching]


# ---------------------------------------------------------------------------
# CSV serialization (Requirements 8.1, 8.8, 8.9, 8.10)
# ---------------------------------------------------------------------------

#: The nine column names of the Consolidated_Sheet header, in order (Requirement
#: 8.1). Kept as an explicit tuple so :func:`render_consolidated_sheet` and
#: :func:`parse_consolidated_sheet` are literal inverses and the header can be
#: validated on parse.
_HEADER_FIELDS: tuple[str, ...] = (
    "record_type",
    "expense_month",
    "date",
    "biller",
    "category",
    "currency",
    "amount",
    "status",
    "note",
)

#: The literal header row (Requirement 8.1), joined once so the writer never
#: rebuilds it and the bytes are stable.
_HEADER_LINE: str = ",".join(_HEADER_FIELDS)

#: RFC 4180 line ending. The whole sheet uses ``\r\n`` regardless of platform,
#: so the output is byte-identical on Linux, macOS, and Windows (Requirement
#: 8.10).
_CRLF = "\r\n"

#: A field must be double-quoted when it contains the delimiter, a double quote,
#: or a line break (Requirement 8.9). No other character forces quoting, so the
#: quoting is *minimal* and therefore deterministic.
_MUST_QUOTE = (",", '"', "\r", "\n")


def _quote_field(value: str) -> str:
    """Quote one CSV field per RFC 4180 minimal quoting (Requirement 8.9).

    A field containing a comma, a double quote, or a line break is wrapped in
    double quotes with every embedded double quote doubled; every other field is
    emitted verbatim. This is deterministic — the same field always produces the
    same bytes — which is what makes the whole sheet byte-stable (8.10).
    """
    if any(ch in value for ch in _MUST_QUOTE):
        return '"' + value.replace('"', '""') + '"'
    return value


def _row_fields(row: SheetRow) -> tuple[str, ...]:
    """Return the nine column values of ``row`` in header order (Requirement 8.1)."""
    return (
        row.record_type,
        row.expense_month,
        row.date,
        row.biller,
        row.category,
        row.currency,
        row.amount,
        row.status,
        row.note,
    )


def render_consolidated_sheet(rows: Sequence[SheetRow]) -> str:
    """Serialize ordered :class:`SheetRow` values to Consolidated_Sheet text.

    Writes the literal header row (Requirement 8.1) followed by one line per
    :class:`SheetRow`, joined with ``\\r\\n`` and with **no** trailing blank line.
    Fields are quoted per RFC 4180 minimal quoting (Requirement 8.9) and amount
    strings are whatever :func:`sheet_rows` already rendered through
    :func:`core.money.format_minor` under each row's own currency (8.8). No
    locale ever participates, so identical rows always yield identical bytes
    (Requirement 8.10). An empty ``rows`` sequence renders the header row alone.
    """
    lines = [_HEADER_LINE]
    for row in rows:
        lines.append(",".join(_quote_field(f) for f in _row_fields(row)))
    return _CRLF.join(lines)


def _parse_records(text: str) -> list[list[str]]:
    """Parse RFC 4180 CSV ``text`` into a list of records (Requirement 8.9).

    A small state machine that is the exact inverse of :func:`_quote_field`:
    it unwraps quoted fields, collapses doubled quotes, and treats a comma, a
    ``\\r\\n``, or a lone ``\\r``/``\\n`` outside quotes as a field or record
    boundary. A line break *inside* a quoted field is preserved as data, so a
    biller name containing a newline survives the round trip.
    """
    records: list[list[str]] = []
    row: list[str] = []
    field: list[str] = []
    in_quotes = False
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if in_quotes:
            if ch == '"':
                # A doubled quote inside a quoted field is one literal quote;
                # a lone quote closes the field.
                if i + 1 < n and text[i + 1] == '"':
                    field.append('"')
                    i += 2
                    continue
                in_quotes = False
                i += 1
                continue
            field.append(ch)
            i += 1
            continue

        if ch == '"':
            in_quotes = True
            i += 1
            continue
        if ch == ",":
            row.append("".join(field))
            field = []
            i += 1
            continue
        if ch in ("\r", "\n"):
            row.append("".join(field))
            field = []
            records.append(row)
            row = []
            # Consume a \r\n pair as a single terminator.
            if ch == "\r" and i + 1 < n and text[i + 1] == "\n":
                i += 2
            else:
                i += 1
            continue
        field.append(ch)
        i += 1

    # The final record has no trailing terminator (render emits none), so close
    # the pending field and row.
    row.append("".join(field))
    records.append(row)
    return records


def parse_consolidated_sheet(text: str) -> list[SheetRow]:
    """Parse Consolidated_Sheet ``text`` back into :class:`SheetRow` values.

    The exact inverse of :func:`render_consolidated_sheet`: the first record must
    be the literal header (Requirement 8.1) and every following record is turned
    into a :class:`SheetRow` in the nine-column header order, with quoting undone
    per RFC 4180 (8.9). Header-only text (the empty-sheet case) parses to an empty
    list, so ``parse ∘ render`` is the identity on the rows.

    Raises :class:`ValueError` if the header is missing or a data record does not
    carry exactly nine columns, since a malformed sheet must not be silently
    reinterpreted.
    """
    if text == "":
        return []

    records = _parse_records(text)
    header = records[0]
    if tuple(header) != _HEADER_FIELDS:
        raise ValueError(
            f"unexpected Consolidated_Sheet header: {header!r}"
        )

    rows: list[SheetRow] = []
    for record in records[1:]:
        if len(record) != len(_HEADER_FIELDS):
            raise ValueError(
                f"row has {len(record)} columns, expected {len(_HEADER_FIELDS)}: "
                f"{record!r}"
            )
        rows.append(
            SheetRow(
                record_type=record[0],  # type: ignore[arg-type]
                expense_month=record[1],
                date=record[2],
                biller=record[3],
                category=record[4],
                currency=record[5],
                amount=record[6],
                status=record[7],
                note=record[8],
            )
        )
    return rows


# ---------------------------------------------------------------------------
# Totals cross-check (Requirements 9.2, 9.3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AggregateTotals:
    """Month_Totals and Grand_Totals recomputed from parsed ``DETAIL`` rows.

    A minimal fold used to cross-check a serialized Consolidated_Sheet against
    itself: the ``MONTH_TOTAL`` and ``GRAND_TOTAL`` rows in the file must equal
    the totals recomputed here from the ``DETAIL`` rows alone (Requirements 9.2,
    9.3). Every value is an integer count of minor units (9.1); currency is part
    of every key so amounts of different currencies never mix (9.4).
    """

    month_totals: Mapping[tuple[str, str], int]
    grand_totals: Mapping[str, int]


def totals_from_detail_rows(rows: Sequence[SheetRow]) -> AggregateTotals:
    """Recompute Month_Totals and Grand_Totals from the ``DETAIL`` rows alone.

    Sums each ``DETAIL`` row's amount — parsed back to minor units by
    :func:`core.money.parse_to_minor` under that row's own currency (8.8) — into
    a ``(expense_month, currency)`` Month_Total (Requirement 9.2), and folds the
    Month_Totals into a per-currency Grand_Total (9.3). Only ``DETAIL`` rows are
    counted: ``CATEGORY_TOTAL``/``MONTH_TOTAL``/``GRAND_TOTAL`` rows are the
    values being cross-checked, and ``SUSPECTED_DUPLICATE`` rows never appear as
    ``DETAIL`` so a duplicate contributes zero (6.6, 9.6). A row missing an
    amount or currency is skipped rather than raising.
    """
    month_totals: dict[tuple[str, str], int] = {}
    grand_totals: dict[str, int] = {}

    for row in rows:
        if row.record_type != "DETAIL":
            continue
        if not row.currency or not row.amount:
            continue
        amount = parse_to_minor(row.amount, row.currency)
        mc_key = (row.expense_month, row.currency)
        month_totals[mc_key] = month_totals.get(mc_key, 0) + amount
        grand_totals[row.currency] = grand_totals.get(row.currency, 0) + amount

    return AggregateTotals(month_totals=month_totals, grand_totals=grand_totals)
