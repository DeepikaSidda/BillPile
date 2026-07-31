"""Sheet_Generator publish handler: atomic Consolidated_Sheet publication.

This is the orchestration half of the Sheet_Generator (design.md,
"Sheet_Generator"). The pure row-ordering and CSV rendering live in
``core.sheet``; this handler is the only place that touches S3 for the published
sheet. It consumes the FIFO ``publish-queue`` — one MessageGroupId per
``user_id`` — so aggregation and publication are serialized per User, and it
publishes with a monotonic concurrency guard so two racing runs always converge
on the later Bill_Record state (Requirement 7.8).

The publish sequence (design.md, "Atomic publish with a concurrency guard"):

1. Read the ``SHEET`` guard item for the User's ``pending_version`` (``v``).
2. Read every Bill_Record of the User, run :func:`core.aggregate.aggregate`, and
   render the Consolidated_Sheet with :func:`core.sheet.sheet_rows` /
   :func:`core.sheet.render_consolidated_sheet`.
3. Claim the publish slot with the monotonic conditional write
   :meth:`adapters.ddb.BillRepository.claim_publish_slot`. A run carrying a stale
   ``v`` fails the condition and exits **without any S3 write**, so an older
   snapshot can never overwrite a newer one.
4. Write the rendered bytes to ``sheets/{user_id}/.tmp/expenses-{v}.csv``.
5. ``CopyObject`` the temp key onto ``sheets/{user_id}/expenses.csv`` — a single
   S3 operation that replaces the published object atomically, so a reader sees
   either the old or the new complete file, never a partial one (Requirement
   7.7).
6. Delete the temp key.

If step 2, 4, or 5 throws, the previously published ``expenses.csv`` is left
untouched and still readable (Requirement 19.5): the atomic replace in step 5 is
the only write that touches the published key, and it either completes or does
not happen at all. A regeneration is triggered within 60 seconds of a create,
correction, deletion, or status change because the queue is fed directly from
the mutation (Requirements 7.6, 14.8, 15.3, 18.4).

Reading ``pending_version``: ``BillRepository`` exposes ``bump_pending_version``
and ``claim_publish_slot`` but (by design of the concurrent task split) no getter
for the current ``pending_version``. To avoid editing ``ddb.py`` while another
task owns it, this handler resolves ``v`` by preferring a ``get_pending_version``
method **if one exists** (a guarded ``getattr`` fallback) and otherwise performs
a documented pragmatic read of the ``SHEET`` guard item through the repository's
own table handle using the ``ddb`` key helpers. Either path is a plain read; no
schema or method is added to ``ddb.py``.

Validates: Requirements 7.1, 7.6, 7.7, 7.8, 14.8, 15.3, 18.4.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol, Sequence, runtime_checkable

from adapters.bedrock import BedrockClient
from adapters.ddb import ENTITY_SHEET, BillRepository, user_pk
from adapters.objects import ObjectStore
from core.aggregate import AggregateSet, aggregate
from core.models import BillRecord, UserSettings
from core.sheet import render_consolidated_sheet, sheet_rows
from core.summary import (
    MonthView,
    allowed_figures,
    build_month_view,
    build_summary_prompt,
    find_unauthorized_figures,
    render_template_summary,
)
from obs.log_safe import (
    METRIC_SHEET_REGENERATIONS,
    STAGE_SHEET,
    emit_metric,
    emit_stage_duration,
    log_event,
    pseudonymize_user,
)

#: The reason recorded on a :class:`PublishOutcome` when the run lost the
#: monotonic publish-slot claim and exited without any S3 write (7.8).
REASON_STALE_VERSION: str = "stale_version"

#: Content type written on the published Consolidated_Sheet object.
_CSV_CONTENT_TYPE: str = "text/csv"

#: Content type written on a published Summary_Document object.
_TXT_CONTENT_TYPE: str = "text/plain"

#: Token ceiling for one Summary_Document generation. The summary is prose of at
#: most 120 words (Requirement 12.3); 512 tokens is a comfortable headroom.
_SUMMARY_MAX_TOKENS: int = 512

#: Reason recorded when a returned summary names a monetary figure the
#: Aggregation_Engine never computed, so the model text is discarded in favour of
#: the deterministic template (Requirement 12.5).
REASON_SUMMARY_FIGURE_NOT_IN_AGGREGATE: str = "summary_figure_not_in_aggregate"

#: Reason recorded when Bedrock is unavailable (a terminal or retryable fault
#: surfaced here) and the template is written instead (Requirement 12.6). Also
#: used when the model returns empty text, which is likewise unusable.
REASON_SUMMARY_MODEL_UNAVAILABLE: str = "summary_model_unavailable"


# ---------------------------------------------------------------------------
# Clock
# ---------------------------------------------------------------------------


@runtime_checkable
class Clock(Protocol):
    """The current-date source injected into :func:`publish`.

    :func:`core.aggregate.aggregate` takes ``today`` as a ``datetime.date`` in
    the User_Time_Zone; injecting it (rather than calling ``date.today()`` deep
    in the handler) keeps the publish path testable with a frozen clock.
    """

    def today(self) -> date:
        """Return the current calendar date."""
        ...


@runtime_checkable
class TextModel(Protocol):
    """The Bedrock text-generation surface the Summary_Writer needs.

    Structurally matches :class:`adapters.bedrock.BedrockClient` so the real
    client is passed in production and a stub in tests. Injecting it (rather than
    reaching for a module-level client) keeps the summary path testable without
    touching AWS.
    """

    def invoke_model(
        self, prompt: str, max_tokens: int, temperature: float = 0.0
    ) -> str:
        """Invoke the model once and return the generated text."""
        ...


class SystemClock:
    """The default :class:`Clock`, reading the system calendar date.

    Tz-correct evaluation of "today" in the User_Time_Zone is only needed by the
    recurring-biller and missing-bill anomalies (Requirement 11), which do not
    affect the emitted CSV rows; the Consolidated_Sheet itself is a pure function
    of the Bill_Records. A real deployment runs in UTC, which is an acceptable
    ``today`` for this must-have path.
    """

    def today(self) -> date:
        return date.today()


# ---------------------------------------------------------------------------
# Outcome
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishOutcome:
    """The result of one :func:`publish` run.

    ``published`` is ``True`` when this run won the publish slot and wrote the
    Consolidated_Sheet; ``False`` when it carried a stale ``version`` and exited
    without any S3 write (7.8). ``version`` is the ``pending_version`` this run
    attempted to publish; ``reason`` carries :data:`REASON_STALE_VERSION` on a
    stale exit and ``None`` on a successful publish.
    """

    published: bool
    version: int
    reason: str | None = None


# ---------------------------------------------------------------------------
# Reads that avoid editing ddb.py
# ---------------------------------------------------------------------------


def _read_pending_version(repo: BillRepository, user_id: str) -> int:
    """Resolve the User's current ``SHEET.pending_version`` (design publish guard).

    Prefers a ``get_pending_version`` method if the repository grows one, and
    otherwise reads the ``SHEET`` guard item directly through the repository's
    table handle using the ``ddb`` key helpers — a documented pragmatic read that
    adds nothing to ``ddb.py``. A missing item or attribute yields ``0``.
    """
    getter = getattr(repo, "get_pending_version", None)
    if callable(getter):
        return int(getter(user_id) or 0)

    resp = repo._table.get_item(
        Key={"PK": user_pk(user_id), "SK": ENTITY_SHEET}
    )
    item = resp.get("Item") or {}
    return int(item.get("pending_version", 0) or 0)


def _read_settings(repo: BillRepository, user_id: str) -> UserSettings:
    """Return the User's :class:`~core.models.UserSettings`, or a default.

    The Consolidated_Sheet is a pure function of the Bill_Records; ``settings``
    only feeds the delta/anomaly layer of :func:`aggregate`, whose Increase_Threshold
    defaults are already the documented ones. Prefers a ``get_settings`` method
    if the repository exposes one, and otherwise falls back to the default
    per-User settings so publication never depends on a getter this task does not
    own.
    """
    getter = getattr(repo, "get_settings", None)
    if callable(getter):
        settings = getter(user_id)
        if settings is not None:
            return settings
    return UserSettings(user_id=user_id)


# ---------------------------------------------------------------------------
# Summary_Writer wiring (Requirements 12.1, 12.5, 12.6, 21.4)
# ---------------------------------------------------------------------------
#
# The per-month hash-skip (21.4): every number in a Summary_Document is a pure
# function of the month's MonthView, so a run whose MonthView is byte-identical
# to the previous run's would produce an identical summary and must skip the
# Bedrock call entirely. ``ddb.py`` is owned by another task and exposes no place
# to store a per-month marker, so the previous MonthView hash is kept as a small
# sidecar object next to the sheet — ``sheets/{user_id}/.summaries/{month}.hash``
# — written through the same ObjectStore used for the publish. On each run the
# handler hashes the freshly-built MonthView, reads the sidecar, and skips the
# Bedrock call and the summary rewrite when the two match. The sidecar is written
# ONLY after the summary object is successfully published, so a failed summary
# write is retried on the next run rather than being silently skipped.
#
# Fallback reasons: an unauthorized figure in the model text discards it for the
# deterministic template with reason ``summary_figure_not_in_aggregate`` (12.5);
# any Bedrock fault (terminal or retryable) surfaced here is caught and the
# template is written with reason ``summary_model_unavailable`` (12.6) rather
# than failing the publish.


def _month_view_hash(view: MonthView) -> str:
    """Return a stable SHA-256 hex digest of a :class:`MonthView` (21.4).

    Every keyed member is reduced to a sorted list of primitive tuples so the
    digest is independent of mapping iteration order and depends only on the
    numeric content the summary is derived from. Two runs producing the same
    MonthView therefore hash identically, which is exactly the condition under
    which the Bedrock call is skipped.
    """
    payload = {
        "month": view.month,
        "month_totals": sorted(view.month_totals.items()),
        "category_subtotals": sorted(
            (currency, str(category), amount)
            for (currency, category), amount in view.category_subtotals.items()
        ),
        "deltas": sorted(
            (currency, str(category), delta.delta_minor, str(delta.pct))
            for (currency, category), delta in view.deltas.items()
        ),
        "largest_bills": sorted(
            (currency, b.bill_id, b.amount_minor, b.biller_name or "")
            for currency, b in view.largest_bills.items()
        ),
        "anomalies": sorted(
            (
                a.flag,
                a.month,
                a.currency or "",
                str(a.category) if a.category is not None else "",
                a.biller or "",
                a.bill_id or "",
                a.detail,
            )
            for a in view.anomalies
        ),
    }
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _read_object_text(
    objects: ObjectStore, key: str, bucket: str
) -> str | None:
    """Return the UTF-8 text of ``key``, or ``None`` if it does not exist.

    A missing sidecar (or any read error) is treated as "no previous hash" so the
    summary is regenerated — the safe default. The stream is always closed.
    """
    try:
        body = objects.get_object_stream(key, bucket=bucket)
    except Exception:  # noqa: BLE001 - missing/unreadable sidecar => regenerate
        return None
    try:
        raw = body.read()
    finally:
        try:
            body.close()
        except Exception:  # noqa: BLE001 - best-effort close
            pass
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


def _summary_text(
    month: str, view: MonthView, model: TextModel
) -> tuple[str, str | None]:
    """Produce one month's Summary_Document text and its fallback reason.

    Invokes Bedrock once (21.4/12.1). On any Bedrock fault the deterministic
    template is returned with reason ``summary_model_unavailable`` (12.6). When
    the model text names a figure absent from :func:`allowed_figures`, the text is
    discarded for the template with reason ``summary_figure_not_in_aggregate``
    (12.5). Empty model output is likewise unusable and falls back to the
    template. A successful, authorized summary returns ``(text, None)``.
    """
    allowed = allowed_figures(view)
    try:
        prompt = build_summary_prompt(month, view)
        text = model.invoke_model(prompt, _SUMMARY_MAX_TOKENS)
    except Exception:  # noqa: BLE001 - terminal or retryable Bedrock fault (12.6)
        return render_template_summary(month, view), REASON_SUMMARY_MODEL_UNAVAILABLE

    if not text.strip():
        return render_template_summary(month, view), REASON_SUMMARY_MODEL_UNAVAILABLE

    if find_unauthorized_figures(text, allowed):
        return (
            render_template_summary(month, view),
            REASON_SUMMARY_FIGURE_NOT_IN_AGGREGATE,
        )

    return text, None


def _generate_summaries(
    user_id: str,
    agg: AggregateSet,
    records: Sequence[BillRecord],
    objects: ObjectStore,
    model: TextModel,
) -> None:
    """Generate and publish a Summary_Document for each month in the aggregate.

    Runs AFTER the atomic sheet publish so a summary failure can never undo the
    already-published ``expenses.csv`` (12.1). Each month is wrapped so one
    month's failure does not abort the others. Per month: build the MonthView,
    hash it, skip when the hash matches the sidecar from the previous run (21.4),
    otherwise generate (or fall back), publish ``summary-{month}.txt``, then
    record the new hash sidecar.
    """
    bucket = objects.sheets_bucket
    user_hash = pseudonymize_user(user_id)

    for month in agg.months:
        try:
            view = build_month_view(month, agg, records)
            new_hash = _month_view_hash(view)
            hash_key = f"sheets/{user_id}/.summaries/{month}.hash"
            summary_key = f"sheets/{user_id}/summary-{month}.txt"

            prev_hash = _read_object_text(objects, hash_key, bucket)
            if prev_hash is not None and prev_hash.strip() == new_hash:
                # 21.4: MonthView unchanged since the previous run — skip the
                # Bedrock call and the summary rewrite entirely.
                log_event(
                    stage=STAGE_SHEET,
                    status="summary_skipped",
                    user=user_hash,
                )
                continue

            text, reason = _summary_text(month, view, model)
            objects.put_object(
                summary_key, text, content_type=_TXT_CONTENT_TYPE, bucket=bucket
            )
            # Record the hash only after a successful summary write so a failed
            # write is retried next run rather than silently skipped.
            objects.put_object(
                hash_key, new_hash, content_type=_TXT_CONTENT_TYPE, bucket=bucket
            )
            log_event(
                stage=STAGE_SHEET,
                status="summary_published",
                error_code=reason,
                user=user_hash,
            )
        except Exception:  # noqa: BLE001 - one month must not abort the others
            log_event(
                stage=STAGE_SHEET,
                status="summary_failed",
                error_code="summary_failed",
                user=user_hash,
            )
            continue


# ---------------------------------------------------------------------------
# Publish
# ---------------------------------------------------------------------------


def publish(
    user_id: str,
    repo: BillRepository,
    objects: ObjectStore,
    clock: Clock,
    model: TextModel | None = None,
) -> PublishOutcome:
    """Regenerate and atomically publish a User's Consolidated_Sheet (Requirements 7, 19.5).

    Runs the six-step publish sequence documented at the top of this module.
    Steps 1–2 (read version, read records, aggregate, render) and the slot claim
    happen before any S3 write, so a stale run exits with
    ``PublishOutcome(published=False, reason="stale_version")`` having touched
    nothing (7.8). The temp write (step 4) and the atomic copy (step 5) are the
    only S3 writes; because the published key is replaced by a single
    ``CopyObject`` and never written to directly, any exception in steps 2, 4, or
    5 leaves the previously published ``expenses.csv`` intact and readable
    (19.5).
    """
    started = time.monotonic()

    # 1. The version this run intends to publish.
    version = _read_pending_version(repo, user_id)

    # 2. Read the whole dataset and render the sheet from it (recompute, never
    #    patch). A throw here happens before any S3 write.
    records = repo.query_user(user_id)
    settings = _read_settings(repo, user_id)
    agg = aggregate(records, settings, clock.today())
    csv_text = render_consolidated_sheet(sheet_rows(records, agg))

    # 3. Claim the publish slot with the monotonic conditional write. A stale
    #    version loses the claim and exits WITHOUT any S3 write (7.8).
    if not repo.claim_publish_slot(user_id, version):
        log_event(
            stage=STAGE_SHEET,
            status="stale",
            user=pseudonymize_user(user_id),
        )
        return PublishOutcome(
            published=False, version=version, reason=REASON_STALE_VERSION
        )

    bucket = objects.sheets_bucket
    tmp_key = f"sheets/{user_id}/.tmp/expenses-{version}.csv"
    published_key = f"sheets/{user_id}/expenses.csv"

    # 4. Write the complete file to the temp key.
    objects.put_object(
        tmp_key, csv_text, content_type=_CSV_CONTENT_TYPE, bucket=bucket
    )

    # 5. Atomic replace: a single CopyObject onto the published key (7.7). If
    #    this throws, the previously published sheet is untouched (19.5).
    objects.copy_object(tmp_key, published_key, bucket=bucket)

    # 6. Delete the temp key. The atomic replace has already succeeded, so a
    #    failure here does not corrupt the published sheet; the temp object is
    #    also swept by the bucket's `.tmp/` lifecycle rule. Swallow the error so
    #    a completed publish is not retried (which would only re-lose the slot).
    try:
        objects.delete_object(tmp_key, bucket=bucket)
    except Exception:  # noqa: BLE001 - best-effort cleanup, publish already done
        log_event(
            stage=STAGE_SHEET,
            status="temp_cleanup_failed",
            error_code="temp_delete_failed",
            user=pseudonymize_user(user_id),
        )

    emit_metric(METRIC_SHEET_REGENERATIONS, 1)
    emit_stage_duration(STAGE_SHEET, (time.monotonic() - started) * 1000.0)
    log_event(
        stage=STAGE_SHEET,
        status="published",
        user=pseudonymize_user(user_id),
    )

    # Summary_Writer: generate and publish one Summary_Document per month AFTER
    # the atomic sheet publish, so a summary failure can never prevent or undo
    # the already-published expenses.csv (12.1). Defensively wrapped so any
    # summary error leaves the successful publish outcome intact.
    summary_model: TextModel = model if model is not None else BedrockClient()
    try:
        _generate_summaries(user_id, agg, records, objects, summary_model)
    except Exception:  # noqa: BLE001 - summaries must never fail a done publish
        log_event(
            stage=STAGE_SHEET,
            status="summary_failed",
            error_code="summary_failed",
            user=pseudonymize_user(user_id),
        )

    return PublishOutcome(published=True, version=version, reason=None)


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------


def _user_id_from_record(record: dict[str, Any]) -> str:
    """Extract the ``user_id`` from one FIFO ``publish-queue`` SQS record.

    The producer (``categorize_handler``) sends a JSON body ``{"user_id": ...}``
    with ``MessageGroupId = user_id`` so publication is serialized per User. The
    body is the source of truth; the ``MessageGroupId`` attribute is the
    fallback when a body is malformed but the group id is present.
    """
    body = record.get("body")
    if body:
        try:
            parsed = json.loads(body)
            user_id = parsed.get("user_id")
            if user_id:
                return str(user_id)
        except (ValueError, TypeError):
            pass

    group_id = record.get("attributes", {}).get("MessageGroupId")
    if group_id:
        return str(group_id)

    raise ValueError("publish message carries no user_id")


def handle(event: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Consume the FIFO ``publish-queue`` with partial-batch failure reporting.

    Each record names one User (per-user MessageGroupId). Records are processed
    in order; on a failure the offending message is reported in
    ``batchItemFailures`` and — because this is a FIFO queue — every later message
    in the **same** MessageGroupId is also reported as a failure so SQS redelivers
    them in order rather than skipping ahead of a stuck User. Messages for other
    groups continue to be processed. Returns the
    ``{"batchItemFailures": [...]}`` shape the Lambda SQS integration expects.
    """
    repo = BillRepository()
    objects = ObjectStore()
    clock: Clock = SystemClock()
    model: TextModel = BedrockClient()

    failures: list[dict[str, str]] = []
    failed_groups: set[str] = set()

    for record in event.get("Records", []):
        message_id = record.get("messageId")
        group_id = record.get("attributes", {}).get("MessageGroupId")

        # Preserve FIFO ordering within a group: once a group has failed, fail
        # every subsequent message in that group without processing it.
        if group_id is not None and group_id in failed_groups:
            if message_id is not None:
                failures.append({"itemIdentifier": message_id})
            continue

        try:
            user_id = _user_id_from_record(record)
            publish(user_id, repo, objects, clock, model)
        except Exception:  # noqa: BLE001 - one bad message must not fail the batch
            if message_id is not None:
                failures.append({"itemIdentifier": message_id})
            if group_id is not None:
                failed_groups.add(group_id)
            log_event(
                stage=STAGE_SHEET,
                status="failed",
                error_code="publish_failed",
            )

    return {"batchItemFailures": failures}
