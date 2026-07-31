"""Notification_Service core: close-out selection and message building (Requirement 18).

Two pure functions sit under the ``closeout_handler`` (design.md,
"Notification_Service"):

* :func:`due_users` — the time-window selector. Given the current UTC instant and
  every User_Settings, it returns the Users for whom, *in their own time zone*,
  the local clock reads 09:00 on the 2nd day of the month (Requirement 18.1). The
  EventBridge schedule fires hourly and the exactly-once guarantee is enforced by
  the ``CLOSEOUT#{month}`` marker in the handler/DB — this function only answers
  "is this the send hour for this User?".
* :func:`build_closeout` — the message builder. Given the :class:`AggregateSet`
  and the Expense_Month to report, it renders a plain-text
  :class:`EmailMessage` carrying the Month_Total per currency, the
  Category_Subtotal breakdown, the Category_Deltas, the needs-review count, every
  Anomaly_Flag, the Summary_Document text, and a presigned link to the
  Consolidated_Sheet (Requirements 18.2, 18.3). A month with no Included
  Bill_Record yields ``None`` so the caller skips the send (Requirement 18.6);
  a ``revised prior month`` section is emitted when revised prior-month totals
  are supplied (Requirement 18.5).

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore`` — it depends only on the standard library (``datetime``,
``zoneinfo``) and other pure ``core`` modules.

Validates: Requirements 18.1, 18.2, 18.3, 18.5, 18.6.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo

from core.aggregate import AggregateSet
from core.models import UserSettings
from core.money import format_minor

#: The local hour at which a Monthly_Close_Out is sent (Requirement 18.1).
CLOSEOUT_HOUR: int = 9

#: The local day of month on which a Monthly_Close_Out is sent (Requirement 18.1).
CLOSEOUT_DAY: int = 2


# ---------------------------------------------------------------------------
# Email message
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EmailMessage:
    """A rendered Monthly_Close_Out ready for the mailer adapter to send.

    Pure data: ``recipient`` is the User's Notification_Email (``None`` when the
    User has not set one), ``subject`` and ``body_text`` are the plain-text
    message. The adapter layer (``adapters/mailer.py``) is the only place that
    turns this into an SES call, keeping this module free of I/O.
    """

    recipient: str | None
    subject: str
    body_text: str


# ---------------------------------------------------------------------------
# Time-window selection (Requirement 18.1)
# ---------------------------------------------------------------------------


def is_due(settings: UserSettings, now_utc: datetime) -> bool:
    """Return whether ``now_utc`` is the close-out send hour for this User.

    ``now_utc`` is converted to the User_Time_Zone; the User is due when the
    local clock reads 09:00 (the hour, ``09:00``–``09:59``) on the 2nd day of
    the month (Requirement 18.1). The hourly schedule means a single local hour
    matches at most once per day, and the ``CLOSEOUT#{month}`` marker in the
    handler makes the actual send exactly-once even if the schedule double-fires.

    A naive ``now_utc`` is treated as already being UTC.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=ZoneInfo("UTC"))
    local = now_utc.astimezone(ZoneInfo(settings.time_zone))
    return local.day == CLOSEOUT_DAY and local.hour == CLOSEOUT_HOUR


def due_users(
    settings: Sequence[UserSettings], now_utc: datetime
) -> list[UserSettings]:
    """Select the Users due a Monthly_Close_Out at ``now_utc`` (Requirement 18.1).

    Pure and total: converts ``now_utc`` into each User's own time zone and keeps
    those for whom the local time is 09:00 on the 2nd of the month. Because the
    check is per-User in the User's zone, a single hourly schedule correctly
    honours every time zone — including offsets that place 09:00-on-the-2nd at a
    different UTC instant, and DST transitions, which ``zoneinfo`` resolves.

    Input order is preserved in the result. The exactly-once send is the
    handler's responsibility via the per-User ``CLOSEOUT#{month}`` marker.
    """
    return [s for s in settings if is_due(s, now_utc)]


# ---------------------------------------------------------------------------
# Message building (Requirements 18.2, 18.3, 18.5, 18.6)
# ---------------------------------------------------------------------------


def _format_pct(pct: "Decimal | str | None") -> str:
    """Render a Category_Delta percentage for the email body.

    ``pct`` is a one-decimal :class:`~decimal.Decimal`, the literal ``"new"``
    when the category appeared this month against a zero preceding subtotal, or
    ``None`` when a percentage is undefined (Requirement 10.3, 10.4).
    """
    if pct is None:
        return "n/a"
    if isinstance(pct, Decimal):
        sign = "+" if pct >= 0 else ""
        return f"{sign}{pct}%"
    return str(pct)


def build_closeout(
    agg: AggregateSet,
    month: str,
    settings: UserSettings,
    summary_text: str,
    sheet_url: str,
    *,
    revised_prior: Mapping[str, Mapping[str, int]] | None = None,
) -> EmailMessage | None:
    """Build the Monthly_Close_Out message for ``month`` (Requirements 18.2, 18.3).

    ``agg`` is the User's :class:`AggregateSet`; the slice for ``month`` is
    derived here directly from ``agg`` (rather than importing the
    ``core.summary`` ``MonthView``) so this task carries no cross-task import
    dependency. The rendered body reports, in order:

    * the Month_Total for ``month`` per currency (Requirement 18.2);
    * the Category_Subtotal breakdown for ``month``;
    * the Category_Delta against the preceding Expense_Month, with the percentage
      change;
    * the count of Bill_Records with Status ``needs_review`` in ``month``;
    * every Anomaly_Flag attached to ``month``;
    * the Summary_Document text (``summary_text``) of ``month`` (Requirement 18.3);
    * a presigned link to the Consolidated_Sheet (``sheet_url``).

    Monetary values are rendered with :func:`core.money.format_minor` using each
    row's own currency exponent, so no ``float`` is involved.

    Returns ``None`` when ``month`` holds no Included Bill_Record — i.e. it has
    no Month_Total — so the caller skips the send (Requirement 18.6).

    ``revised_prior`` maps a previously-closed Expense_Month to its revised
    ``{currency: Month_Total}`` after a ``late_arrival`` Bill_Record landed in
    it; when non-empty a ``revised prior month`` section is appended
    (Requirement 18.5). The recipient is the User's Notification_Email.
    """
    # Month_Total per currency for this month (Requirement 18.2).
    month_totals = {
        currency: total
        for (m, currency), total in agg.month_totals.items()
        if m == month
    }

    # Requirement 18.6: a month with no Included Bill_Record (no Month_Total) is
    # skipped entirely.
    if not month_totals:
        return None

    lines: list[str] = [f"Monthly close-out for {month}", ""]

    lines.append("Month total:")
    for currency in sorted(month_totals):
        lines.append(f"  {currency} {format_minor(month_totals[currency], currency)}")
    lines.append("")

    # Category_Subtotal breakdown for this month (Requirement 18.2).
    subtotals = sorted(
        (
            (currency, category, amount)
            for (m, currency, category), amount in agg.category_subtotals.items()
            if m == month
        ),
        key=lambda row: (row[0], row[1]),
    )
    lines.append("Category breakdown:")
    if subtotals:
        for currency, category, amount in subtotals:
            lines.append(f"  {category} ({currency}): {format_minor(amount, currency)}")
    else:
        lines.append("  (none)")
    lines.append("")

    # Category_Delta against the preceding Expense_Month (Requirement 18.2).
    deltas = sorted(
        (
            (currency, category, delta)
            for (m, currency, category), delta in agg.deltas.items()
            if m == month
        ),
        key=lambda row: (row[0], row[1]),
    )
    lines.append("Change vs previous month:")
    if deltas:
        for currency, category, delta in deltas:
            change = format_minor(delta.delta_minor, currency)
            if delta.delta_minor > 0:
                change = f"+{change}"
            lines.append(
                f"  {category} ({currency}): {change} ({_format_pct(delta.pct)})"
            )
    else:
        lines.append("  (none)")
    lines.append("")

    # Needs-review count for this month (Requirement 18.2).
    review_count = agg.needs_review_count.get(month, 0)
    lines.append(f"Needs review: {review_count}")
    lines.append("")

    # Every Anomaly_Flag attached to this month (Requirement 18.2).
    anomalies = [a for a in agg.anomalies if a.month == month]
    lines.append("Anomalies:")
    if anomalies:
        for a in sorted(
            anomalies,
            key=lambda x: (
                x.flag,
                x.currency or "",
                x.category or "",
                x.biller or "",
                x.bill_id or "",
            ),
        ):
            target = a.category or a.biller or a.bill_id or ""
            suffix = f" ({target})" if target else ""
            lines.append(f"  {a.flag}{suffix}")
    else:
        lines.append("  (none)")
    lines.append("")

    # Summary_Document text (Requirement 18.3).
    lines.append("Summary:")
    lines.append(summary_text.strip() if summary_text else "(no summary available)")
    lines.append("")

    # Revised prior month section for late-arriving bills (Requirement 18.5).
    if revised_prior:
        lines.append("revised prior month:")
        for prior_month in sorted(revised_prior):
            currency_totals = revised_prior[prior_month]
            for currency in sorted(currency_totals):
                lines.append(
                    f"  {prior_month} {currency} "
                    f"{format_minor(currency_totals[currency], currency)}"
                )
        lines.append("")

    # Link to the Consolidated_Sheet (Requirement 18.2).
    lines.append(f"Sheet: {sheet_url}")

    return EmailMessage(
        recipient=settings.notification_email,
        subject=f"Monthly close-out for {month}",
        body_text="\n".join(lines),
    )
