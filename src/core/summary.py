"""Summary_Writer: the plain-language monthly summary and its figure guard.

The Summary_Writer turns one month's :class:`~core.aggregate.AggregateSet` slice
into a short prose Summary_Document (Requirement 12). The model is only ever
shown numbers the Aggregation_Engine already computed — pre-rendered through
:func:`core.money.format_minor` — and is instructed to copy those figures
verbatim and invent none (12.2, 12.3, 12.4).

The enforcement of "no invented number" is mechanical, not a matter of trusting
the instruction (design.md, "Bedrock Usage", Decision 12). :func:`allowed_figures`
is the whitelist of every numeric token the system itself computed for the month;
:func:`find_unauthorized_figures` extracts every numeric token from a returned
text and returns those absent from the whitelist. When that list is non-empty the
returned text is discarded in favour of :func:`render_template_summary` (12.5),
which is pure, deterministic, and draws every figure straight from the
:class:`MonthView`, so the published summary can never contain a number the
Aggregation_Engine did not compute (Property 17).

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore`` — it depends only on the standard library and other ``core``
modules. The Bedrock call, the hash-skip, and the fallback wiring live in the
handler layer (task 16.3).

Validates: Requirements 12.2, 12.3, 12.4, 12.5, 12.6.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence

from core.aggregate import AggregateSet, Anomaly, CategoryDelta
from core.models import BillRecord, Category
from core.money import format_minor

#: The Anomaly_Flag the summary must call out by name (Requirement 12.3).
_UNUSUAL_INCREASE = "unusual_increase"

#: The prose length ceiling the model is instructed to respect (Requirement 12.3).
MAX_SUMMARY_WORDS = 120


# ---------------------------------------------------------------------------
# MonthView: the one-month slice of an AggregateSet
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LargestBill:
    """The largest single Included Bill_Record of a (month, currency) (12.2).

    Carries the resolved ``amount_minor`` and ``biller_name`` so the summary can
    name it in prose; ``bill_id`` is retained for reference. Built from
    :attr:`~core.aggregate.AggregateSet.largest_bill` (which stores only the
    ``bill_id``) by resolving that id against the Bill_Records passed to
    :func:`build_month_view`.
    """

    bill_id: str
    currency: str
    amount_minor: int
    biller_name: str | None = None


@dataclass(frozen=True)
class MonthView:
    """The slice of an :class:`~core.aggregate.AggregateSet` for one month (12.2).

    Holds everything the Summary_Writer is allowed to mention: the Month_Total
    per currency, every Category_Subtotal, every Category_Delta, the largest
    Included Bill_Record per currency, and every Anomaly attached to the month.
    All monetary values are integer minor units (Requirement 9.1); rendering to
    a decimal string is always via :func:`core.money.format_minor`.
    """

    month: str
    month_totals: Mapping[str, int]
    category_subtotals: Mapping[tuple[str, Category], int]
    deltas: Mapping[tuple[str, Category], CategoryDelta]
    largest_bills: Mapping[str, LargestBill]
    anomalies: tuple[Anomaly, ...] = ()


def build_month_view(
    month: str,
    aggregate: AggregateSet,
    bills: Sequence[BillRecord] = (),
) -> MonthView:
    """Build the :class:`MonthView` for ``month`` from an ``AggregateSet`` (12.2).

    Filters every keyed member of ``aggregate`` down to the requested ``month``:
    the Month_Totals (keyed ``(month, currency)``), the Category_Subtotals and
    Category_Deltas (keyed ``(month, currency, category)``), and the Anomalies
    (``anomaly.month == month``). The largest Included Bill_Record per currency
    is resolved from :attr:`AggregateSet.largest_bill` — which stores only a
    ``bill_id`` — by looking that id up among ``bills`` so its amount and biller
    can be named. A ``bill_id`` that resolves to no record, or to a record with
    no amount, is skipped rather than raising, so a MonthView can always be
    built.
    """
    bill_by_id: dict[str, BillRecord] = {b.bill_id: b for b in bills}

    month_totals: dict[str, int] = {
        currency: amount
        for (m, currency), amount in aggregate.month_totals.items()
        if m == month
    }
    category_subtotals: dict[tuple[str, Category], int] = {
        (currency, category): amount
        for (m, currency, category), amount in aggregate.category_subtotals.items()
        if m == month
    }
    deltas: dict[tuple[str, Category], CategoryDelta] = {
        (currency, category): delta
        for (m, currency, category), delta in aggregate.deltas.items()
        if m == month
    }

    largest_bills: dict[str, LargestBill] = {}
    for (m, currency), bill_id in aggregate.largest_bill.items():
        if m != month or bill_id is None:
            continue
        rec = bill_by_id.get(bill_id)
        if rec is None or rec.amount_minor is None:
            continue
        largest_bills[currency] = LargestBill(
            bill_id=bill_id,
            currency=currency,
            amount_minor=rec.amount_minor,
            biller_name=rec.biller_name,
        )

    anomalies = tuple(a for a in aggregate.anomalies if a.month == month)

    return MonthView(
        month=month,
        month_totals=month_totals,
        category_subtotals=category_subtotals,
        deltas=deltas,
        largest_bills=largest_bills,
        anomalies=anomalies,
    )


# ---------------------------------------------------------------------------
# Prompt construction (Requirements 12.2, 12.3, 12.4)
# ---------------------------------------------------------------------------


def _unusual_increase_categories(view: MonthView) -> list[Category]:
    """Return the categories carrying an ``unusual_increase`` flag, sorted (12.3)."""
    seen: set[Category] = set()
    for anomaly in view.anomalies:
        if anomaly.flag == _UNUSUAL_INCREASE and anomaly.category is not None:
            seen.add(anomaly.category)
    return sorted(seen)


def _largest_category(view: MonthView) -> tuple[str, Category, int] | None:
    """Return the largest ``(currency, category, amount)`` Category_Subtotal.

    Ties are broken by currency then category so the choice is deterministic and
    independent of iteration order. ``None`` when there are no subtotals.
    """
    best: tuple[str, Category, int] | None = None
    for (currency, category), amount in view.category_subtotals.items():
        if best is None:
            best = (currency, category, amount)
            continue
        # Higher amount wins; ties resolve on the smaller (currency, category)
        # so the choice is deterministic and order-independent.
        if amount > best[2] or (
            amount == best[2] and (currency, category) < (best[0], best[1])
        ):
            best = (currency, category, amount)
    return best


def build_summary_prompt(month: str, view: MonthView) -> str:
    """Build the Bedrock prompt for ``month`` from pre-rendered figures (12.2–12.4).

    The prompt supplies ONLY figure strings already rendered by
    :func:`core.money.format_minor` — the model never sees a raw minor-unit
    integer or a Bill_Record — and instructs it to write prose of at most
    :data:`MAX_SUMMARY_WORDS` words reporting the largest Category, the largest
    single Bill, and every Category flagged ``unusual_increase``, using only the
    figures provided and inventing none.
    """
    lines: list[str] = [
        f"You are writing a short household spending summary for {month}.",
        f"Write plain prose of at most {MAX_SUMMARY_WORDS} words.",
        "Report the largest category, the largest single bill, and every "
        "category flagged as an unusual increase.",
        "Use only the figures listed below. Copy each figure exactly as written. "
        "Do not invent, compute, or estimate any number.",
        "",
        "Month totals:",
    ]

    for currency in sorted(view.month_totals):
        rendered = format_minor(view.month_totals[currency], currency)
        lines.append(f"  - {rendered} {currency}")

    lines.append("Category subtotals:")
    for currency, category in sorted(view.category_subtotals):
        amount = view.category_subtotals[(currency, category)]
        rendered = format_minor(amount, currency)
        lines.append(f"  - {category}: {rendered} {currency}")

    lines.append("Largest single bill:")
    if view.largest_bills:
        for currency in sorted(view.largest_bills):
            bill = view.largest_bills[currency]
            rendered = format_minor(bill.amount_minor, currency)
            name = bill.biller_name or "unknown biller"
            lines.append(f"  - {name}: {rendered} {currency}")
    else:
        lines.append("  - none")

    lines.append("Categories flagged as unusual increases:")
    flagged = _unusual_increase_categories(view)
    if flagged:
        for category in flagged:
            lines.append(f"  - {category}")
    else:
        lines.append("  - none")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Figure guard (Requirement 12.5)
# ---------------------------------------------------------------------------

# A numeric token: either digit groups separated by thousands commas (with an
# optional fractional part), or a plain run of digits with an optional
# fractional part. Currency symbols and letters are outside the match and so are
# ignored, and a leading sign is not captured (its sign is irrelevant to the
# whitelist comparison).
_NUMERIC_TOKEN = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")


def _canonical(token: str) -> str:
    """Normalize a numeric token to its comma-free canonical form.

    Thousands separators are stripped so ``"1,234.56"`` and ``"1234.56"`` compare
    equal. The figures the system computes (via :func:`core.money.format_minor`)
    never carry thousands separators, so this is exactly the form stored in the
    whitelist.
    """
    return token.replace(",", "")


def _pct_variants(pct: Decimal) -> set[str]:
    """Return the canonical string variants of a delta percentage.

    A percentage is compared on its magnitude (a decrease of ``30.0`` reads the
    same as ``30.0`` once the sign is dropped, since the extractor never keeps a
    sign). Both the one-decimal form the engine computes (``"30.0"``) and the
    bare-integer form a model might write for a whole number (``"30"``) are
    admitted.
    """
    magnitude = abs(pct)
    variants = {str(magnitude)}
    if magnitude == magnitude.to_integral_value():
        variants.add(str(int(magnitude)))
    return variants


def allowed_figures(view: MonthView) -> frozenset[str]:
    """Return every numeric token the system computed for the month (12.4, 12.5).

    The whitelist is, in canonical (comma-free) form:

    * every Month_Total, rendered by :func:`core.money.format_minor`;
    * every Category_Subtotal, likewise rendered;
    * every Category_Delta absolute value, rendered in the same currency;
    * every numeric Category_Delta percentage (and its whole-number variant);
    * every largest-bill amount, rendered;
    * the bare integers ``0``–``100`` that appear in ordinary prose; and
    * the month and year digits (e.g. ``"2025"``, ``"03"``, ``"3"``).

    Any monetary figure in a returned text that is not in this set is, by
    Requirement 12.5, one the Aggregation_Engine never computed.
    """
    figures: set[str] = set()

    for currency, amount in view.month_totals.items():
        figures.add(_canonical(format_minor(amount, currency)))

    for (currency, _category), amount in view.category_subtotals.items():
        figures.add(_canonical(format_minor(amount, currency)))

    for (currency, _category), delta in view.deltas.items():
        figures.add(_canonical(format_minor(abs(delta.delta_minor), currency)))
        if isinstance(delta.pct, Decimal):
            figures.update(_pct_variants(delta.pct))

    for currency, bill in view.largest_bills.items():
        figures.add(_canonical(format_minor(bill.amount_minor, currency)))

    # Bare integers that appear naturally in prose.
    for i in range(0, 101):
        figures.add(str(i))

    # Month and year digits of the YYYY-MM month string.
    year, _, mon = view.month.partition("-")
    if year:
        figures.add(year)
    if mon:
        figures.add(mon)
        figures.add(str(int(mon)))

    return frozenset(figures)


def find_unauthorized_figures(text: str, allowed: frozenset[str]) -> list[str]:
    """Return the numeric tokens in ``text`` absent from ``allowed`` (12.5).

    Every numeric token is extracted by regex — tolerating thousands separators
    and surrounding currency symbols — and normalized to the same canonical form
    the whitelist uses. Tokens present in ``allowed`` are dropped; the rest are
    returned in order of first appearance, without duplicates. A non-empty result
    means the text names a figure the system did not compute, and the caller must
    fall back to :func:`render_template_summary`.
    """
    unauthorized: list[str] = []
    seen: set[str] = set()
    for match in _NUMERIC_TOKEN.finditer(text):
        canonical = _canonical(match.group())
        if canonical in allowed or canonical in seen:
            continue
        seen.add(canonical)
        unauthorized.append(canonical)
    return unauthorized


# ---------------------------------------------------------------------------
# Template fallback (Requirements 12.5, 12.6)
# ---------------------------------------------------------------------------


def render_template_summary(month: str, view: MonthView) -> str:
    """Render a deterministic summary from the ``MonthView`` alone (12.5, 12.6).

    Pure and always-succeeding: every figure is taken straight from ``view`` and
    rendered with :func:`core.money.format_minor`, so the output can never carry
    a number the Aggregation_Engine did not compute (Property 17). Used whenever
    the model's text names an unauthorized figure (12.5) or Bedrock is
    unavailable (12.6). Handles an empty month gracefully.
    """
    sentences: list[str] = []

    if view.month_totals:
        totals = ", ".join(
            f"{format_minor(view.month_totals[currency], currency)} {currency}"
            for currency in sorted(view.month_totals)
        )
        sentences.append(f"In {month}, total spending was {totals}.")
    else:
        sentences.append(f"In {month}, no spending was recorded.")

    largest = _largest_category(view)
    if largest is not None:
        currency, category, amount = largest
        rendered = format_minor(amount, currency)
        sentences.append(
            f"The largest category was {category} at {rendered} {currency}."
        )

    if view.largest_bills:
        parts: list[str] = []
        for currency in sorted(view.largest_bills):
            bill = view.largest_bills[currency]
            rendered = format_minor(bill.amount_minor, currency)
            name = bill.biller_name or "an unnamed biller"
            parts.append(f"{name} at {rendered} {currency}")
        sentences.append("The largest single bill was " + "; ".join(parts) + ".")

    flagged = _unusual_increase_categories(view)
    if flagged:
        sentences.append(
            "Categories with an unusual increase: " + ", ".join(flagged) + "."
        )

    return " ".join(sentences)
