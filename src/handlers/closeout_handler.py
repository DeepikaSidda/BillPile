"""Notification_Service handler: send the Monthly_Close_Out email (Requirement 18).

An EventBridge Scheduler rule fires this handler **hourly**. The pure selection
and message-building logic lives in :mod:`core.closeout`; this handler is the
orchestration half — the only place that reads User_Settings, aggregates a
User's records, reads the published Summary_Document, presigns the sheet, claims
the exactly-once marker, and sends through Amazon SES.

Per hourly fire, :func:`run_closeout`:

1. Loads every User's settings (:meth:`~adapters.ddb.BillRepository.get_all_settings`)
   and selects the due Users with :func:`core.closeout.due_users` — those for
   whom, in their own time zone, the local clock reads 09:00 on the 2nd of the
   month (Requirement 18.1).
2. For each due User the reported Expense_Month is the just-ended month,
   ``prev_month`` of the User's current local month. Exactly-once is guarded by a
   ``CLOSEOUT#{month}`` marker: the handler conditionally creates it and skips
   the send when a marker already exists, so a double-fired schedule sends at
   most once (Requirement 18.1).
3. It reads the User's records, runs :func:`core.aggregate.aggregate`, reuses the
   already-published ``summary-{month}.txt`` when present (a short template
   otherwise), presigns the Consolidated_Sheet for the link, and builds the
   message with :func:`core.closeout.build_closeout`. A month with no Included
   Bill_Record yields ``None`` and the send is skipped (Requirement 18.6). The
   message is sent via :func:`adapters.mailer.send_email`.
4. One User's failure is isolated: it is logged through :mod:`obs.log_safe` and
   the remaining Users are still processed.

The same fire also emits the stuck-``processing`` sweep metric backing the
Requirement 22.5 alarm (Bill_Records stuck in ``processing`` beyond 15 minutes).

Validates: Requirements 18.1, 18.4, 18.6, 22.5.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from botocore.exceptions import ClientError

from adapters.ddb import ENTITY_BILL, BillRepository
from adapters.mailer import send_email as ses_send_email
from adapters.objects import ObjectStore
from core.aggregate import aggregate
from core.closeout import EmailMessage, due_users
from core.closeout import build_closeout as build_closeout_message
from core.models import Status
from core.month import prev_month
from obs.log_safe import emit_metric, log_event, pseudonymize_user

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Age past which a Bill_Record still in ``processing`` is considered stuck and
#: counted into the Requirement 22.5 sweep metric.
STUCK_PROCESSING_MINUTES: int = 15

#: The metric name backing the Requirement 22.5 alarm (count of Bill_Records in
#: ``processing`` older than :data:`STUCK_PROCESSING_MINUTES`).
METRIC_STUCK_PROCESSING: str = "stuck_processing_bills"

#: Content stage tag used on this handler's structured log lines.
_STAGE_CLOSEOUT: str = "closeout"

#: Type of the injected send function, so tests can pass a fake mailer.
SendEmail = Callable[[EmailMessage], Any]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _summary_key(user_id: str, month: str) -> str:
    """The published Summary_Document key for one Expense_Month (design.md)."""
    return f"sheets/{user_id}/summary-{month}.txt"


def _sheet_key(user_id: str) -> str:
    """The published Consolidated_Sheet key for a User (design.md)."""
    return f"sheets/{user_id}/expenses.csv"


def _load_summary(objects: ObjectStore, user_id: str, month: str) -> str:
    """Return the published Summary_Document text, or a short fallback template.

    Reuses ``sheets/{user_id}/summary-{month}.txt`` when the Summary_Writer has
    already published it (Requirement 18.3). When the object is absent (or the
    read fails) a short template stands in so the close-out still carries prose;
    the numeric sections built by :func:`core.closeout.build_closeout` are always
    present regardless.
    """
    key = _summary_key(user_id, month)
    try:
        body = objects.get_object_stream(key, bucket=objects.sheets_bucket)
        try:
            raw = body.read()
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        text = text.strip()
        if text:
            return text
    except ClientError:
        pass
    except Exception:  # noqa: BLE001 - a summary read must never abort the send
        pass
    return (
        f"Summary for {month} is not available yet; the figures above are the "
        "close-out totals, and the linked sheet has the full breakdown."
    )


def _presign_sheet(objects: ObjectStore, user_id: str) -> str:
    """Presign the Consolidated_Sheet link, best-effort.

    A presign failure (e.g. an unconfigured bucket) must not stop delivery of the
    numeric close-out, so a failure degrades to an empty link rather than raising.
    """
    try:
        return objects.presign_get(_sheet_key(user_id))
    except Exception:  # noqa: BLE001 - the link is best-effort; numbers still go
        return ""


def _parse_dt(value: Any) -> datetime | None:
    """Parse a stored ISO datetime string to an aware ``datetime`` (UTC assumed)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def emit_stuck_processing_metric(
    repo: BillRepository, now_utc: datetime
) -> int:
    """Emit the count of Bill_Records stuck in ``processing`` (Requirement 22.5).

    Scans for ``processing`` Bill_Records whose upload timestamp is older than
    :data:`STUCK_PROCESSING_MINUTES` and emits the count as
    :data:`METRIC_STUCK_PROCESSING`, which a CloudWatch alarm watches for a value
    greater than 0. Best-effort: any read failure emits nothing and returns 0 so
    the close-out itself is never blocked by the sweep. Returns the emitted count.
    """
    from boto3.dynamodb.conditions import Attr

    cutoff = now_utc - timedelta(minutes=STUCK_PROCESSING_MINUTES)
    try:
        items = repo._scan_all(
            FilterExpression=Attr("entity").eq(ENTITY_BILL)
            & Attr("status").eq(Status.PROCESSING.value)
        )
    except Exception:  # noqa: BLE001 - the sweep is best-effort
        return 0

    stuck = 0
    for item in items:
        uploaded = _parse_dt(item.get("uploaded_at"))
        if uploaded is not None and uploaded <= cutoff:
            stuck += 1

    emit_metric(METRIC_STUCK_PROCESSING, stuck)
    return stuck


# ---------------------------------------------------------------------------
# Core orchestration
# ---------------------------------------------------------------------------


def _send_for_user(
    settings: Any,
    now_utc: datetime,
    repo: BillRepository,
    objects: ObjectStore,
    send: SendEmail,
) -> str:
    """Send (or skip) the Monthly_Close_Out for one due User.

    Returns one of ``"sent"``, ``"skipped_marker"`` (a close-out was already
    sent for the month), ``"skipped_empty"`` (no Included Bill_Record — 18.6), or
    ``"skipped_no_recipient"`` (the User set no Notification_Email).
    """
    user_id = settings.user_id
    local = now_utc.astimezone(ZoneInfo(settings.time_zone))
    month = prev_month(local.strftime("%Y-%m"))

    # Exactly-once guard: claim the CLOSEOUT#{month} marker before sending. A
    # marker that already exists means this month was already closed out (18.1).
    if not repo.claim_closeout_marker(user_id, month, at=now_utc):
        return "skipped_marker"

    records = repo.query_user(user_id)
    agg = aggregate(records, settings, local.date())
    summary_text = _load_summary(objects, user_id, month)
    sheet_url = _presign_sheet(objects, user_id)

    message = build_closeout_message(
        agg, month, settings, summary_text, sheet_url
    )

    # Requirement 18.6: a month with no Included Bill_Record is skipped. The
    # marker stays so a later record for the month is treated as a late arrival.
    if message is None:
        return "skipped_empty"

    if message.recipient is None:
        return "skipped_no_recipient"

    send(message)
    return "sent"


def run_closeout(
    now_utc: datetime,
    repo: BillRepository,
    objects: ObjectStore,
    *,
    send: SendEmail = ses_send_email,
) -> dict[str, int]:
    """Run one hourly close-out pass and return a per-outcome tally.

    Enumerates every User, selects the due ones with :func:`core.closeout.due_users`,
    and sends each a Monthly_Close_Out with per-User error isolation: an exception
    for one User is logged and the rest still run (Requirement 18.1). Emits the
    Requirement 22.5 stuck-``processing`` sweep metric on every fire, independent
    of whether any User is due.
    """
    tally: dict[str, int] = {
        "sent": 0,
        "skipped_marker": 0,
        "skipped_empty": 0,
        "skipped_no_recipient": 0,
        "failed": 0,
    }

    # The stuck-processing sweep runs every fire (22.5), before the sends, so an
    # error in a send never suppresses the operational signal.
    emit_stuck_processing_metric(repo, now_utc)

    all_settings = repo.get_all_settings()
    for settings in due_users(all_settings, now_utc):
        try:
            outcome = _send_for_user(settings, now_utc, repo, objects, send)
            tally[outcome] = tally.get(outcome, 0) + 1
            log_event(
                stage=_STAGE_CLOSEOUT,
                status=outcome,
                user=pseudonymize_user(settings.user_id),
            )
        except Exception:  # noqa: BLE001 - one User's failure must not stop others
            tally["failed"] += 1
            log_event(
                stage=_STAGE_CLOSEOUT,
                status="failed",
                error_code="closeout_send_failed",
                user=pseudonymize_user(settings.user_id),
            )

    return tally


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------


def handle(event: dict[str, Any], ctx: Any) -> dict[str, int]:
    """EventBridge Scheduler entry point (fires hourly).

    Resolves the current instant in UTC, wires the real repository, object store,
    and SES mailer, and runs one close-out pass. Returns the per-outcome tally so
    the invocation record carries a summary of what the fire did.
    """
    now_utc = datetime.now(timezone.utc)
    repo = BillRepository()
    objects = ObjectStore()
    return run_closeout(now_utc, repo, objects)
