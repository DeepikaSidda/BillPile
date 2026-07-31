"""Aggregation_Engine: the one-pass totals fold over a User's Bill_Records.

The whole engine is a pure function over a list of records — no I/O, no clock
except an injected ``today`` (design.md, "Aggregation_Engine"). A single
iteration over the records accumulates the per-(month, currency, category)
Category_Subtotals, the largest Included Bill_Record per (month, currency), and
the needs-review count per month. The Month_Totals are then a fold of the
subtotals and the Grand_Totals a fold of the Month_Totals — derived strictly
from the accumulators, never from a second scan of the records. That is what
makes Requirements 9.2, 9.3, and 9.5 hold *by construction* rather than by
assertion.

Because each Included record contributes to exactly one
``(month, currency, category)`` key and currency is part of every key, amounts
of different currencies can never land in the same accumulator (Requirement
9.4), and each record is counted in exactly one Category_Subtotal and one
Month_Total per currency (Requirement 9.5). All arithmetic is integer
Amount_Minor arithmetic (Requirement 9.1).

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore`` — it depends only on the standard library and other ``core``
modules.

Validates: Requirements 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 13.2, 20.3. The
month-over-month deltas (Requirement 10), recurring-biller and anomaly
detection (Requirement 11), and the full Reporting_Period parser (Requirement
16) are layered on in later tasks (4.4, 15, 18.1); the corresponding fields are
present here but left empty.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, Mapping, Sequence

from core.dedupe import normalize_biller
from core.models import BillRecord, Category, Status, UserSettings
from core.month import next_month, prev_month

#: Quantum used to round a Category_Delta percentage to one decimal place
#: (Requirement 10.3). Rounding is ROUND_HALF_UP so the tie case is defined.
_ONE_DP = Decimal("0.1")

# ---------------------------------------------------------------------------
# Reporting period
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReportingPeriod:
    """A selection of Expense_Months to restrict an aggregation to (Requirement 16).

    Expressed as a single month (``start == end``), an inclusive ``YYYY-MM``
    range, or all months (``all_months`` set, the :data:`ALL_MONTHS` sentinel).
    Month strings compare correctly with ordinary string comparison because the
    ``YYYY-MM`` form is zero-padded and fixed-width.

    Full parsing of a raw request value — including the ``start > end`` error
    and the default-to-current-month behaviour — is Requirement 16 and lives in
    ``core.period`` (task 18.1). This dataclass carries only what the
    Aggregation_Engine needs to filter records before the pass.
    """

    start: str | None = None
    end: str | None = None
    all_months: bool = False

    def contains(self, month: str) -> bool:
        """Return whether ``month`` (``YYYY-MM``) falls within this period.

        :data:`ALL_MONTHS` contains every month. A bounded period contains a
        month when it is not before ``start`` and not after ``end``; an open
        bound (``None``) is treated as unbounded on that side.
        """
        if self.all_months:
            return True
        if self.start is not None and month < self.start:
            return False
        if self.end is not None and month > self.end:
            return False
        return True


#: The sentinel Reporting_Period that includes every Expense_Month. The default
#: for :func:`aggregate`, and what the API uses for ``period=all`` (16.1).
ALL_MONTHS: ReportingPeriod = ReportingPeriod(all_months=True)


# ---------------------------------------------------------------------------
# Derived types (fully populated by later tasks)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CategoryDelta:
    """The signed month-over-month change of one Category_Subtotal (Requirement 10).

    ``delta_minor`` is the current subtotal minus the immediately preceding
    month's subtotal in the same currency; ``pct`` is the percentage change as a
    one-decimal :class:`~decimal.Decimal`, the literal ``"new"`` when the
    preceding subtotal was 0 and the current is positive, or ``None`` when both
    sides are 0. Populated by task 4.4.
    """

    delta_minor: int
    pct: "Decimal | Literal['new'] | None"


@dataclass(frozen=True)
class RecurringStats:
    """Recurring-biller statistics over the Recurrence_Window (Requirement 11).

    Populated by task 15. Present here so the :class:`AggregateSet` shape is
    stable across tasks.
    """

    months_present: tuple[str, ...] = ()
    window_months: tuple[str, str, str] | tuple[()] = ()
    mean_minor_by_currency: Mapping[str, int] = field(default_factory=dict)
    latest_day_of_month: int = 0
    is_recurring: bool = False


@dataclass(frozen=True)
class Anomaly:
    """One Anomaly_Flag attached to a month, category, biller, or bill (Requirement 11).

    Populated by tasks 4.4 and 15. Present here so the :class:`AggregateSet`
    shape is stable across tasks.
    """

    flag: "Literal['missing_expected_bill', 'unusual_increase', 'suspected_duplicate']"
    month: str
    currency: str | None = None
    category: Category | None = None
    biller: str | None = None
    bill_id: str | None = None
    detail: str = ""


# ---------------------------------------------------------------------------
# Aggregate set
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AggregateSet:
    """The complete set of numeric values produced for a User (glossary Aggregate_Set).

    Every monetary value is an integer count of minor units (Requirement 9.1).
    Currency is part of every subtotal and month-total key, so per-currency
    separation is a property of the key space rather than a check (Requirement
    9.4).

    The ``deltas``, ``recurring``, and ``anomalies`` members are filled by later
    tasks (4.4, 15); this task populates ``category_subtotals``, ``month_totals``,
    ``grand_totals``, ``largest_bill``, ``needs_review_count``, and ``months``.
    """

    category_subtotals: Mapping[tuple[str, str, Category], int]
    month_totals: Mapping[tuple[str, str], int]
    grand_totals: Mapping[str, int]
    largest_bill: Mapping[tuple[str, str], str | None]
    needs_review_count: Mapping[str, int]
    months: Sequence[str]
    deltas: Mapping[tuple[str, str, Category], CategoryDelta] = field(
        default_factory=dict
    )
    recurring: Mapping[str, RecurringStats] = field(default_factory=dict)
    anomalies: Sequence[Anomaly] = ()


# ---------------------------------------------------------------------------
# Inclusion rule
# ---------------------------------------------------------------------------

#: The Statuses whose Bill_Records are counted in totals (glossary Included). A
#: ``needs_review`` record is Included (Requirement 13.2); ``deleted``,
#: ``suspected_duplicate``, ``failed``, and ``processing`` records are not
#: (Requirement 9.6).
_INCLUDED_STATUSES: frozenset[Status] = frozenset(
    {Status.CONFIRMED, Status.NEEDS_REVIEW}
)


def is_included(rec: BillRecord) -> bool:
    """Return whether ``rec`` is counted in totals (glossary Included).

    ``True`` exactly when the Status is ``confirmed`` or ``needs_review``
    (Requirements 9.6, 13.2). Every other Status — ``deleted``,
    ``suspected_duplicate``, ``failed``, and the transient ``processing`` —
    is Excluded, so a deleted, duplicate, or failed record can never inflate a
    total.
    """
    return rec.status in _INCLUDED_STATUSES


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def aggregate(
    records: Sequence[BillRecord],
    settings: UserSettings,
    today: date,
    period: ReportingPeriod = ALL_MONTHS,
) -> AggregateSet:
    """Compute the :class:`AggregateSet` for a User in one pass (Requirement 9).

    A single iteration over ``records`` accumulates:

    * ``category_subtotals[(month, currency, category)] += amount_minor`` for
      every Included record that falls within ``period`` (Requirements 9.1, 9.5);
    * ``largest_bill[(month, currency)]`` — the ``bill_id`` of the largest
      Included Bill_Record, ties broken by ``bill_id`` so the choice is
      deterministic and order-independent;
    * ``needs_review_count[month]`` — the number of Included records whose Status
      is ``needs_review`` (Requirement 13.2), supporting the needs-review count
      the API returns.

    The Month_Totals and Grand_Totals are then derived strictly from those
    accumulators, never from a second scan:

    * ``month_totals[(m, c)] = Σ category_subtotals[(m, c, *)]`` (Requirement 9.2);
    * ``grand_totals[c] = Σ month_totals[(*, c)]`` (Requirement 9.3).

    Records outside ``period`` are filtered before the pass, so restricted
    totals are exactly the totals of the restricted set (Requirement 16.2).
    Records missing an ``expense_month``, an ``amount_minor``, or a ``currency``
    are skipped gracefully rather than raising, since a malformed record must
    never abort a whole aggregation run. All arithmetic is integer minor-unit
    arithmetic (Requirement 9.1).

    ``settings`` and ``today`` are accepted now because the delta, recurring, and
    anomaly layers (tasks 4.4, 15) need the Increase_Threshold and the current
    day of month; this task does not yet read them.
    """
    category_subtotals: dict[tuple[str, str, Category], int] = {}
    needs_review_count: dict[str, int] = {}
    # Track the largest included bill per (month, currency) as an
    # (amount_minor, bill_id) tuple so ties resolve deterministically on bill_id.
    largest_by_key: dict[tuple[str, str], tuple[int, str]] = {}
    observed_months: set[str] = set()

    for rec in records:
        if not is_included(rec):
            continue

        month = rec.expense_month
        currency = rec.currency
        amount = rec.amount_minor

        # Skip malformed records gracefully — a missing month, currency, or
        # amount cannot be placed in a unique (month, currency, category) key.
        if month is None or currency is None or amount is None:
            continue

        # Reporting_Period restriction happens before accumulation (16.2).
        if not period.contains(month):
            continue

        category = rec.effective_category
        key = (month, currency, category)
        category_subtotals[key] = category_subtotals.get(key, 0) + amount

        observed_months.add(month)

        if rec.status == Status.NEEDS_REVIEW:
            needs_review_count[month] = needs_review_count.get(month, 0) + 1

        mc_key = (month, currency)
        candidate = (amount, rec.bill_id)
        current_best = largest_by_key.get(mc_key)
        if current_best is None or candidate > current_best:
            largest_by_key[mc_key] = candidate

    # Month_Total as a fold of the Category_Subtotals (Requirement 9.2).
    month_totals: dict[tuple[str, str], int] = {}
    for (month, currency, _category), amount in category_subtotals.items():
        mc_key = (month, currency)
        month_totals[mc_key] = month_totals.get(mc_key, 0) + amount

    # Grand_Total as a fold of the Month_Totals (Requirement 9.3).
    grand_totals: dict[str, int] = {}
    for (_month, currency), amount in month_totals.items():
        grand_totals[currency] = grand_totals.get(currency, 0) + amount

    largest_bill: dict[tuple[str, str], str | None] = {
        mc_key: bill_id for mc_key, (_amount, bill_id) in largest_by_key.items()
    }

    # Month-over-month Category_Deltas and the unusual_increase anomalies they
    # imply (Requirement 10), derived purely from the Category_Subtotals.
    deltas, delta_anomalies = _compute_deltas(category_subtotals, settings)

    # Recurring-biller statistics and the Requirement 11 anomalies, derived from
    # the full stored record set (the Recurrence_Window is a fixed three-month
    # lookback from ``today`` and is independent of the Reporting_Period). Both
    # are built from sorted accumulators so upload order cannot reach the result
    # (11.4). The current Expense_Month and the current day of month are taken
    # from the injected ``today``.
    current_month = today.strftime("%Y-%m")
    recurring = recurring_billers(records, current_month, today)
    recurring_anomalies = _recurring_anomalies(
        records, recurring, current_month, today, settings
    )

    # Preserve the delta-derived unusual_increase anomalies (10.5) and append the
    # recurring-biller anomalies (11.2, 11.3) — never drop either set.
    anomalies = delta_anomalies + recurring_anomalies

    months = _contiguous_months(observed_months)

    return AggregateSet(
        category_subtotals=category_subtotals,
        month_totals=month_totals,
        grand_totals=grand_totals,
        largest_bill=largest_bill,
        needs_review_count=needs_review_count,
        months=months,
        deltas=deltas,
        recurring=recurring,
        anomalies=anomalies,
    )


def _compute_deltas(
    category_subtotals: Mapping[tuple[str, str, Category], int],
    settings: UserSettings,
) -> tuple[
    dict[tuple[str, str, Category], CategoryDelta],
    tuple[Anomaly, ...],
]:
    """Compute the Category_Deltas and unusual_increase anomalies (Requirement 10).

    A delta is produced for every ``(month, currency, category)`` for which a
    Category_Subtotal exists in that month *or* in the immediately preceding
    month (Requirement 10.1); an absent subtotal on either side counts as 0
    (Requirement 10.2). The candidate key set is therefore every observed key
    plus every observed key shifted forward one calendar month, so a category
    that appears only in the earlier month still yields a delta in the later one.

    ``delta_minor`` is ``current - previous``. The percentage change is the delta
    divided by the preceding subtotal times 100, as a one-decimal
    :class:`~decimal.Decimal` when the preceding subtotal is positive (10.3);
    the literal ``"new"`` when the preceding subtotal is 0 and the current is
    positive (10.4); and ``None`` otherwise (both sides 0, or a non-positive
    preceding subtotal for which a percentage is undefined). When a numeric
    percentage exceeds ``settings.increase_threshold_pct`` an ``unusual_increase``
    Anomaly is attached to that ``(month, category)`` pair (10.5).

    ``prev(month)`` is the calendar-preceding month string computed
    arithmetically by :func:`core.month.prev_month`, so a gap month is handled
    without a lookup table. Candidate keys are visited in sorted order so the
    anomaly sequence is deterministic and independent of upload order.
    """
    candidates: set[tuple[str, str, Category]] = set()
    for month, currency, category in category_subtotals:
        candidates.add((month, currency, category))
        candidates.add((next_month(month), currency, category))

    deltas: dict[tuple[str, str, Category], CategoryDelta] = {}
    anomalies: list[Anomaly] = []
    threshold = Decimal(settings.increase_threshold_pct)

    for month, currency, category in sorted(candidates):
        current = category_subtotals.get((month, currency, category), 0)
        previous = category_subtotals.get(
            (prev_month(month), currency, category), 0
        )
        delta_minor = current - previous

        pct: "Decimal | Literal['new'] | None"
        if previous > 0:
            pct = (Decimal(delta_minor * 100) / Decimal(previous)).quantize(
                _ONE_DP, rounding=ROUND_HALF_UP
            )
        elif previous == 0 and current > 0:
            pct = "new"
        else:
            pct = None

        deltas[(month, currency, category)] = CategoryDelta(
            delta_minor=delta_minor, pct=pct
        )

        # An unusual_increase is a numeric percentage strictly above the
        # Increase_Threshold; the "new" case is not a numeric increase (10.5).
        if isinstance(pct, Decimal) and pct > threshold:
            anomalies.append(
                Anomaly(
                    flag="unusual_increase",
                    month=month,
                    currency=currency,
                    category=category,
                )
            )

    return deltas, tuple(anomalies)


# ---------------------------------------------------------------------------
# Recurring billers and Requirement 11 anomalies
# ---------------------------------------------------------------------------


def _window_months(current_month: str) -> tuple[str, str, str]:
    """Return the Recurrence_Window: the 3 months preceding ``current_month``.

    Ascending, computed arithmetically with :func:`core.month.prev_month` so a
    gap month needs no lookup table (glossary Recurrence_Window). For
    ``"2024-04"`` this is ``("2024-01", "2024-02", "2024-03")``.
    """
    m1 = prev_month(current_month)
    m2 = prev_month(m1)
    m3 = prev_month(m2)
    return (m3, m2, m1)


def recurring_billers(
    records: Sequence[BillRecord],
    current_month: str,
    today: date,
) -> dict[str, RecurringStats]:
    """Compute per-biller recurrence statistics over the Recurrence_Window (Requirement 11).

    A normalized biller_name (Requirement 6.3) is a Recurring_Biller when it has
    an Included Bill_Record in at least 2 of the 3 Expense_Months of the
    Recurrence_Window — the three months immediately preceding ``current_month``
    (11.1). For each biller the returned :class:`RecurringStats` carries:

    * ``months_present`` — every Expense_Month in which the biller has an
      Included record, ascending;
    * ``window_months`` — the three Recurrence_Window months, ascending;
    * ``mean_minor_by_currency`` — for each currency, the integer division of the
      sum of that biller's window Amount_Minor by the count of its window
      records in that currency; the remainder is discarded deliberately and
      consistently so the comparison in 11.3 is reproducible;
    * ``latest_day_of_month`` — the latest day of month observed on the biller's
      window records (from each record's effective date), 0 when none carried a
      date;
    * ``is_recurring`` — whether at least 2 window months are present (11.1).

    Every accumulator is a set or a per-currency sum built by folding over the
    records, and each biller is emitted in sorted order, so the result is
    independent of the order in which records were uploaded (11.4).
    """
    window = _window_months(current_month)
    window_set = frozenset(window)

    months_by_biller: dict[str, set[str]] = {}
    window_sum: dict[str, dict[str, int]] = {}
    window_count: dict[str, dict[str, int]] = {}
    latest_day: dict[str, int] = {}

    for rec in records:
        if not is_included(rec):
            continue
        month = rec.expense_month
        if month is None:
            continue

        biller = normalize_biller(rec.biller_name)
        months_by_biller.setdefault(biller, set()).add(month)

        # Only records within the Recurrence_Window feed the mean and the latest
        # observed day of month.
        if month in window_set:
            currency = rec.currency
            amount = rec.amount_minor
            if currency is not None and amount is not None:
                sums = window_sum.setdefault(biller, {})
                counts = window_count.setdefault(biller, {})
                sums[currency] = sums.get(currency, 0) + amount
                counts[currency] = counts.get(currency, 0) + 1

            effective = rec.effective_date
            if effective is not None:
                latest_day[biller] = max(latest_day.get(biller, 0), effective.day)

    stats: dict[str, RecurringStats] = {}
    for biller in sorted(months_by_biller):
        present = months_by_biller[biller]
        sums = window_sum.get(biller, {})
        counts = window_count.get(biller, {})

        mean_by_currency: dict[str, int] = {}
        for currency in sorted(sums):
            count = counts[currency]
            if count > 0:
                # Integer division; remainder discarded deliberately (11.3).
                mean_by_currency[currency] = sums[currency] // count

        stats[biller] = RecurringStats(
            months_present=tuple(sorted(present)),
            window_months=window,
            mean_minor_by_currency=mean_by_currency,
            latest_day_of_month=latest_day.get(biller, 0),
            is_recurring=len(window_set & present) >= 2,
        )

    return stats


def _recurring_anomalies(
    records: Sequence[BillRecord],
    recurring: Mapping[str, RecurringStats],
    current_month: str,
    today: date,
    settings: UserSettings,
) -> tuple[Anomaly, ...]:
    """Compute the Requirement 11 anomalies from recurring-biller statistics.

    Two flags, both derived from the sorted ``recurring`` mapping and the record
    set so they are order-independent (11.4):

    * ``missing_expected_bill`` — for a Recurring_Biller that has no Included
      record in ``current_month`` and whose ``latest_day_of_month`` in the
      window is strictly before ``today.day`` (11.2). Emitted per biller in
      sorted order.
    * ``unusual_increase`` — for any Included Bill_Record of a Recurring_Biller
      whose Amount_Minor exceeds the window mean for its currency by more than
      the Increase_Threshold, tested in pure integer arithmetic as
      ``amount > mean * (100 + threshold) // 100`` (11.3). Emitted per record in
      ascending ``bill_id`` order so the sequence is deterministic.
    """
    threshold = settings.increase_threshold_pct
    anomalies: list[Anomaly] = []

    # missing_expected_bill — a recurring biller absent from the current month
    # past its usual day of month (11.2).
    for biller in sorted(recurring):
        stats = recurring[biller]
        if not stats.is_recurring:
            continue
        if current_month in stats.months_present:
            continue
        if today.day > stats.latest_day_of_month:
            anomalies.append(
                Anomaly(
                    flag="missing_expected_bill",
                    month=current_month,
                    biller=biller,
                )
            )

    # unusual_increase — an Included record of a recurring biller above the
    # window mean by more than the Increase_Threshold (11.3). Sorted by bill_id.
    included = sorted(
        (rec for rec in records if is_included(rec)),
        key=lambda rec: rec.bill_id,
    )
    for rec in included:
        stats = recurring.get(normalize_biller(rec.biller_name))
        if stats is None or not stats.is_recurring:
            continue

        currency = rec.currency
        amount = rec.amount_minor
        if currency is None or amount is None:
            continue

        mean = stats.mean_minor_by_currency.get(currency)
        if mean is None:
            continue

        if amount > (mean * (100 + threshold)) // 100:
            anomalies.append(
                Anomaly(
                    flag="unusual_increase",
                    month=rec.expense_month
                    if rec.expense_month is not None
                    else current_month,
                    currency=currency,
                    category=rec.effective_category,
                    biller=normalize_biller(rec.biller_name),
                    bill_id=rec.bill_id,
                )
            )

    return tuple(anomalies)


def _contiguous_months(observed: set[str]) -> tuple[str, ...]:
    """Return the observed Expense_Months as an ascending, contiguous range.

    From the earliest observed month to the latest inclusive, filling any gap
    months so month-over-month comparison (Requirement 10) has a predecessor for
    every month. An empty observation set yields an empty tuple.
    """
    if not observed:
        return ()
    start = min(observed)
    end = max(observed)
    result: list[str] = []
    cursor = start
    while cursor <= end:
        result.append(cursor)
        if cursor == end:
            break
        cursor = next_month(cursor)
    return tuple(result)
