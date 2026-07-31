"""Shared Hypothesis strategies for the receipt-to-spreadsheet property tests.

Every property-based test in this suite draws its inputs from the composable
strategies defined here. The generators deliberately reach the boundary and
adversarial cases called out in design.md ("Tooling") so that the boundary
acceptance criteria get covered without a hand-written test each:

* multiple currencies, including a zero-exponent currency (``JPY``) and a
  three-exponent currency (``KWD``) (Requirements 3.6, 8.9);
* biller names containing commas, double quotes, newlines, mixed case, and
  irregular internal/edge whitespace (Requirements 6.3, 8.9);
* missing dates on both bills and receipts, producing the upload-date month
  fallback (Requirements 3.7, 5.6);
* month gaps across a generated set (Requirement 10.4);
* negative amounts (refunds);
* records in every ``Status`` value (Requirement 13.1);
* groups of records sharing one ``Duplicate_Key``;
* confidence values at exactly ``0.80`` and just below it (Requirements 13.1);
* upload instants within an hour of a month boundary across several IANA time
  zones (Requirements 5.6, 21.1 boundary shape).

The strategies build real ``core.models`` instances and keep each generated
``BillRecord`` internally consistent — an effective amount that the aggregation
engine can read, a ``YYYY-MM`` ``expense_month`` paired with the ``MonthRule``
that would have produced it, and a stable, sortable ``bill_id`` — so that the
aggregation and sheet property tests can consume a generated set directly.

This module lives under ``tests/`` and imports only ``core`` (never ``boto3``).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hypothesis import strategies as st

from core.models import (
    CATEGORY_DOMAIN,
    BillRecord,
    DocumentType,
    ExtractedFields,
    LineItem,
    MonthRule,
    Status,
    UserSettings,
)

# ---------------------------------------------------------------------------
# Fixed pools
# ---------------------------------------------------------------------------

#: A spread of ISO 4217 codes that deliberately includes a zero-exponent
#: currency (``JPY``, ``KRW``) and three-exponent currencies (``KWD``, ``BHD``)
#: alongside ordinary two-exponent ones, so money rendering and per-currency
#: separation are exercised at every exponent (Requirements 3.6, 8.9, 9.4).
_CURRENCIES: tuple[str, ...] = ("INR", "USD", "EUR", "GBP", "JPY", "KRW", "KWD", "BHD")

#: A selection of IANA time zones spanning positive, negative, fractional, and
#: extreme UTC offsets so that instants near a month boundary land in different
#: months depending on the zone (Requirement 5.6).
_TIME_ZONES: tuple[str, ...] = (
    "UTC",
    "Asia/Kolkata",  # +05:30, fractional offset
    "America/New_York",  # negative offset, DST
    "Europe/London",
    "Asia/Tokyo",
    "Pacific/Kiritimati",  # +14:00, earliest zone
    "Pacific/Honolulu",  # -10:00
    "Australia/Sydney",
)

#: Biller names carrying every character class the CSV writer must quote and
#: escape per RFC 4180 (Requirement 8.9): commas, double quotes, newlines, plus
#: mixed case and irregular leading/trailing/internal whitespace (Requirement
#: 6.3 normalization).
_TRICKY_BILLERS: tuple[str, ...] = (
    "Tata Power",
    "ACME, Inc.",
    'Bob "The Grocer" Ltd',
    "Line1\nLine2 Utilities",
    "  Leading And Trailing  ",
    "Mixed   Internal\tWhitespace",
    "MiXeD CaSe PoWeR",
    'quote"and,comma\nand-break',
    "café münchen",
    "",
)

# ---------------------------------------------------------------------------
# Primitive strategies
# ---------------------------------------------------------------------------


@st.composite
def currencies(draw: st.DrawFn) -> str:
    """An ISO 4217 currency code drawn from a multi-exponent pool."""
    return draw(st.sampled_from(_CURRENCIES))


@st.composite
def time_zones(draw: st.DrawFn) -> str:
    """An IANA time-zone string valid for ``zoneinfo.ZoneInfo``."""
    return draw(st.sampled_from(_TIME_ZONES))


@st.composite
def expense_months(draw: st.DrawFn) -> str:
    """A ``YYYY-MM`` Expense_Month string (Requirement 5, glossary).

    Spans several years so that a set of records naturally exhibits month gaps
    (Requirement 10.4) and adjacent-month deltas (Requirement 10.1).
    """
    year = draw(st.integers(min_value=2020, max_value=2030))
    month = draw(st.integers(min_value=1, max_value=12))
    return f"{year:04d}-{month:02d}"


def _biller_names() -> st.SearchStrategy[str]:
    """Biller names: curated adversarial values plus free text.

    Free text is drawn from a character set that includes the CSV-hostile
    characters (comma, double quote, newline) and whitespace so Hypothesis can
    synthesize its own tricky names beyond the curated list.
    """
    free = st.text(
        alphabet=st.characters(
            whitelist_categories=("Lu", "Ll", "Nd", "Zs"),
            whitelist_characters=',"\n\t ',
        ),
        max_size=40,
    )
    return st.one_of(st.sampled_from(_TRICKY_BILLERS), free)


def _amounts_minor() -> st.SearchStrategy[int]:
    """A signed integer Amount_Minor, including negatives (refunds) and zero."""
    return st.integers(min_value=-10_000_000, max_value=10_000_000)


def _confidence_scores() -> st.SearchStrategy[float]:
    """A Confidence_Score in ``[0.0, 1.0]`` biased to the 0.80 threshold.

    Includes exactly ``0.80`` (the Confidence_Threshold, which is *not* below the
    threshold) and values just below it, so the needs-review boundary in
    Requirement 13.1 is hit exactly rather than approached.
    """
    return st.one_of(
        st.just(0.80),
        st.just(0.7999999999),
        st.just(0.79),
        st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    )


def _optional_dates() -> st.SearchStrategy[date | None]:
    """A calendar date, or ``None`` to model a field the document omitted."""
    return st.one_of(
        st.none(),
        st.dates(min_value=date(2020, 1, 1), max_value=date(2031, 12, 31)),
    )


@st.composite
def instants_near_month_boundary(draw: st.DrawFn) -> datetime:
    """A timezone-aware UTC instant within one hour of a month boundary.

    Combined with a User_Time_Zone whose offset is not a whole number of hours,
    these instants land on either side of the month line depending on the zone
    (Requirement 5.6, upload-date month conversion).
    """
    year = draw(st.integers(min_value=2020, max_value=2030))
    month = draw(st.integers(min_value=1, max_value=12))
    boundary = datetime(year, month, 1, tzinfo=timezone.utc)
    offset_seconds = draw(st.integers(min_value=-3600, max_value=3600))
    return boundary + timedelta(seconds=offset_seconds)


# ---------------------------------------------------------------------------
# User identity and settings
# ---------------------------------------------------------------------------


def _user_ids() -> st.SearchStrategy[str]:
    """A short opaque user identifier."""
    return st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789",
        min_size=4,
        max_size=12,
    )


def _emails() -> st.SearchStrategy[str | None]:
    """A Notification_Email, or ``None`` when the User has set none."""
    local = st.text(alphabet="abcdefghijklmnopqrstuvwxyz.", min_size=1, max_size=10)
    domain = st.sampled_from(("example.com", "mail.test", "household.local"))
    return st.one_of(st.none(), st.builds(lambda u, d: f"{u}@{d}", local, domain))


@st.composite
def user_settings(draw: st.DrawFn, *, user_id: str | None = None) -> UserSettings:
    """A ``UserSettings`` record (glossary User_Settings).

    ``reporting_currencies`` is a non-empty ordered tuple whose first entry is
    the default currency used when a document carries none (Requirement 3.6).
    """
    uid = user_id if user_id is not None else draw(_user_ids())
    tz = draw(time_zones())
    reporting = draw(st.lists(currencies(), min_size=1, max_size=4, unique=True))
    email = draw(_emails())
    threshold = draw(st.integers(min_value=0, max_value=200))
    return UserSettings(
        user_id=uid,
        time_zone=tz,
        reporting_currencies=tuple(reporting),
        notification_email=email,
        increase_threshold_pct=threshold,
    )


# ---------------------------------------------------------------------------
# Model (Bedrock) response text
# ---------------------------------------------------------------------------


def _category_labels() -> st.SearchStrategy[str]:
    """Category labels: in-domain, out-of-domain, and near-miss spellings."""
    out_of_domain = st.sampled_from(
        ["Utilities", "Groçeries", "rent", "OTHER", "misc", "Food & Drink", ""]
    )
    return st.one_of(st.sampled_from(sorted(CATEGORY_DOMAIN)), out_of_domain)


@st.composite
def model_response_text(draw: st.DrawFn) -> str:
    """Arbitrary and near-miss Amazon Bedrock output text (Property 15).

    Exercises the Category parser against clean JSON, JSON wrapped in a Markdown
    fence, malformed near-JSON (trailing commas, unquoted values), bare labels,
    and fully arbitrary text — the full range of strings a model could emit
    (Requirement 4.2 clamp to the Category_Domain).
    """
    label = draw(_category_labels())
    kind = draw(st.integers(min_value=0, max_value=6))
    if kind == 0:  # clean JSON object
        return json.dumps({"category": label})
    if kind == 1:  # JSON wrapped in a Markdown code fence
        return f"```json\n{json.dumps({'category': label})}\n```"
    if kind == 2:  # near-miss JSON: trailing comma
        return '{"category": "' + label + '",}'
    if kind == 3:  # near-miss JSON: unquoted value
        return "{category: " + label + "}"
    if kind == 4:  # bare label, possibly with surrounding prose
        return f"The category is {label}."
    if kind == 5:  # bare label only
        return label
    # kind == 6: fully arbitrary text (may or may not mention a label)
    return draw(st.text(max_size=200))


# ---------------------------------------------------------------------------
# Bill records
# ---------------------------------------------------------------------------


def _year_month(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _instant_month(dt: datetime, tz: str) -> str:
    local = dt.astimezone(ZoneInfo(tz))
    return f"{local.year:04d}-{local.month:02d}"


def _bill_id(index: int) -> str:
    """A fixed-width, zero-padded id whose lexical order equals creation order.

    ULIDs are monotonic and give a total tie-break order for Requirement 8.4;
    a zero-padded counter reproduces that ordering property deterministically
    inside a generated set.
    """
    return f"BILL{index:020d}"


@st.composite
def _shared_duplicate_key(draw: st.DrawFn) -> dict:
    """The Duplicate_Key-defining fields shared by a duplicate group.

    A group of records built with the same values here collides on the
    Duplicate_Key tuple (normalized biller, period start, period end, currency,
    Amount_Minor) of Requirement 6, regardless of differing image bytes.
    """
    start = draw(st.dates(min_value=date(2020, 1, 1), max_value=date(2031, 11, 30)))
    end = draw(st.dates(min_value=start, max_value=date(2031, 12, 31)))
    return {
        "biller_name": draw(_biller_names()),
        "billing_period_start": start,
        "billing_period_end": end,
        "currency": draw(currencies()),
        "amount_minor": draw(st.integers(min_value=1, max_value=10_000_000)),
    }


@st.composite
def bill_record(
    draw: st.DrawFn,
    *,
    user_id: str | None = None,
    bill_id: str | None = None,
    status: Status | None = None,
    shared_key: dict | None = None,
) -> BillRecord:
    """A single internally consistent ``BillRecord``.

    The effective ``amount_minor`` is populated in the field that
    ``ExtractedFields.amount_minor`` reads for the drawn ``document_type``, and
    ``expense_month``/``month_rule`` are derived through the Requirement 5
    cascade so the record is ready for aggregation and sheet rendering. When
    ``shared_key`` is supplied the record is forced to a ``bill``/``statement``
    carrying that group's Duplicate_Key fields.
    """
    uid = user_id if user_id is not None else draw(_user_ids())
    bid = bill_id if bill_id is not None else _bill_id(draw(st.integers(0, 10**9)))
    rec_status = status if status is not None else draw(st.sampled_from(list(Status)))
    tz = draw(time_zones())
    uploaded_at = draw(instants_near_month_boundary())

    if shared_key is not None:
        doc_type = draw(st.sampled_from([DocumentType.BILL, DocumentType.STATEMENT]))
        biller = shared_key["biller_name"]
        currency = shared_key["currency"]
        billing_start = shared_key["billing_period_start"]
        billing_end = shared_key["billing_period_end"]
        purchase = draw(_optional_dates())
        amount = shared_key["amount_minor"]
    else:
        doc_type = draw(st.sampled_from(list(DocumentType)))
        biller = draw(_biller_names())
        currency = draw(currencies())
        billing_start = draw(_optional_dates())
        billing_end = draw(_optional_dates())
        purchase = draw(_optional_dates())
        amount = draw(st.one_of(st.none(), _amounts_minor()))

    # Place the amount where ExtractedFields.amount_minor will read it.
    if doc_type in (DocumentType.BILL, DocumentType.STATEMENT):
        amount_due, total_amount = amount, None
    else:
        amount_due, total_amount = None, amount

    due_date = draw(_optional_dates())
    paid_flag = draw(st.one_of(st.none(), st.booleans()))

    line_item_count = draw(st.integers(min_value=0, max_value=3))
    items = tuple(
        LineItem(
            description=draw(_biller_names()),
            quantity=draw(st.one_of(st.none(), st.integers(1, 50))),
            unit_price_minor=draw(st.one_of(st.none(), _amounts_minor())),
            amount_minor=draw(st.one_of(st.none(), _amounts_minor())),
            currency=currency,
        )
        for _ in range(line_item_count)
    )

    fields = ExtractedFields(
        document_type=doc_type,
        biller_name=biller,
        bill_number=draw(st.one_of(st.none(), st.text(max_size=12))),
        billing_period_start=billing_start,
        billing_period_end=billing_end,
        due_date=due_date,
        purchase_date=purchase,
        amount_due=amount_due,
        total_amount=total_amount,
        currency=currency,
        paid_flag=paid_flag,
        line_items=items,
    )

    # Requirement 5 cascade, kept consistent with the stored month_rule.
    if doc_type in (DocumentType.BILL, DocumentType.STATEMENT) and billing_end is not None:
        month, rule = _year_month(billing_end), MonthRule.BILLING_PERIOD_END
    elif doc_type in (DocumentType.BILL, DocumentType.STATEMENT) and purchase is not None:
        month, rule = _year_month(purchase), MonthRule.PURCHASE_DATE_FOR_BILL
    elif doc_type is DocumentType.RECEIPT and purchase is not None:
        month, rule = _year_month(purchase), MonthRule.PURCHASE_DATE
    else:
        month, rule = _instant_month(uploaded_at, tz), MonthRule.UPLOAD_DATE

    # A failed record is never assigned an Expense_Month (Requirement 5.1).
    if rec_status is Status.FAILED:
        expense_month: str | None = None
        month_rule: MonthRule | None = None
    else:
        expense_month, month_rule = month, rule

    # Per-field confidences, with the low-confidence set derived consistently.
    conf_field_names = ["biller_name", "amount_minor", "currency", "category"]
    if billing_end is not None:
        conf_field_names.append("billing_period_end")
    field_confidences = {
        name: draw(_confidence_scores()) for name in conf_field_names
    }
    low_confidence_fields = tuple(
        sorted(name for name, score in field_confidences.items() if score < 0.80)
    )

    category = draw(st.one_of(st.none(), st.sampled_from(sorted(CATEGORY_DOMAIN))))
    duplicate_of = (
        draw(st.one_of(st.none(), st.just(_bill_id(draw(st.integers(0, 10**9))))))
        if rec_status is Status.SUSPECTED_DUPLICATE
        else None
    )

    return BillRecord(
        bill_id=bid,
        user_id=uid,
        status=rec_status,
        fields=fields,
        uploaded_at=uploaded_at,
        content_hash=draw(
            st.one_of(
                st.none(),
                st.text(alphabet="0123456789abcdef", min_size=8, max_size=64),
            )
        ),
        object_keys=(f"uploads/{uid}/{bid}",),
        category=category,
        category_confidence=field_confidences["category"],
        expense_month=expense_month,
        month_rule=month_rule,
        field_confidences=field_confidences,
        low_confidence_fields=low_confidence_fields,
        corrections={},
        anomaly_flags=(),
        duplicate_of=duplicate_of,
        reason=None,
        attempts=draw(st.integers(min_value=0, max_value=3)),
        late_arrival=draw(st.booleans()),
        created_at=uploaded_at,
        updated_at=uploaded_at,
    )


@st.composite
def bill_records(
    draw: st.DrawFn,
    *,
    min_size: int = 0,
    max_size: int = 8,
    user_id: str | None = None,
) -> list[BillRecord]:
    """A set of ``BillRecord`` instances owned by one User.

    Records carry unique, order-encoding ``bill_id`` values, so a permutation of
    the list is a permutation only of upload order (Properties 12, 14). The
    stream mixes standalone records with occasional duplicate groups whose
    members share one Duplicate_Key (Requirement 6), and the drawn field ranges
    cover the full spread of currencies, statuses, missing dates, month gaps,
    negative amounts, and threshold confidences described in design.md.
    """
    uid = user_id if user_id is not None else draw(_user_ids())
    count = draw(st.integers(min_value=min_size, max_value=max_size))

    records: list[BillRecord] = []
    index = 0
    while len(records) < count:
        remaining = count - len(records)
        if remaining >= 2 and draw(st.booleans()):
            group_size = draw(st.integers(min_value=2, max_value=min(3, remaining)))
            shared = draw(_shared_duplicate_key())
            for _ in range(group_size):
                records.append(
                    draw(bill_record(user_id=uid, bill_id=_bill_id(index), shared_key=shared))
                )
                index += 1
        else:
            records.append(draw(bill_record(user_id=uid, bill_id=_bill_id(index))))
            index += 1

    return records
