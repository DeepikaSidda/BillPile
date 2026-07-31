"""API_Service Lambda entry point: routing, auth-scoping, and presign.

This is the single Lambda behind the API Gateway **HTTP API v2** (Lambda proxy)
integration (design.md, "API_Service"). It parses the v2 event shape, dispatches
on a route table, and never lets a caller reach another User's data.

The one rule that makes cross-user access *structurally* impossible rather than a
check that could be forgotten (Requirements 20.1, 20.2):

    ``user_id`` is read ONLY from the validated Cognito JWT ``sub`` claim
    (``event.requestContext.authorizer.jwt.claims.sub``) — NEVER from a path,
    query-string, or body parameter.

Every route reads the caller through :func:`caller_id` and passes it to the
adapters as the owning ``user_id``. A request that does not carry a validated
``sub`` claim is rejected before any route runs.

Routes implemented here (task 11.1):

======  ===================  ============================================
Method  Path                 Behaviour
======  ===================  ============================================
POST    ``/uploads/presign``  Presigned upload for ``uploads/{sub}/…`` (1.7, 20.6)
GET     ``/settings``         Return the caller's User_Settings
PUT     ``/settings``         Upsert the caller's User_Settings
======  ===================  ============================================

The bill routes (``/bills…``), the totals route (``/totals``), the sheet route
(``/sheet``), and the anomalies route (``/anomalies``, task 15.3 — the
Anomaly_Flag set of a Reporting_Period, Requirement 11.5) are tasks 11.2 / 11.3 /
15.3. They extend this handler by adding
entries to :data:`ROUTES` — the route table is the extension point; the router,
the auth-scoping, the body/query parsing, and the response helpers below are
already general over any route. The :func:`not_found` helper implements the
"404 with an empty body for a not-owned resource" contract (20.2) those routes
need.

Validates: Requirements 1.7 (presigned upload scoped to the caller's prefix),
20.1 and 20.2 (identity taken only from the JWT ``sub``; cross-user reads reveal
nothing), 20.6 (presigned upload is write-only, prefix-pinned, 15-minute).
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Literal, Mapping
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from adapters.ddb import BillRepository
from adapters.objects import ObjectStore, UnsupportedExtensionError
from core.aggregate import AggregateSet, Anomaly, aggregate
from core.confidence import is_review_resolved
from core.dedupe import duplicate_key, duplicate_key_hash
from core.models import (
    CORRECTABLE_FIELDS,
    BillRecord,
    InvalidCorrectionFieldError,
    MonthRule,
    Status,
    UserSettings,
    apply_correction,
    merge_corrections,
)
from core.money import format_minor
from core.month import assign_expense_month
from core.period import InvalidReportingPeriod, parse_period
from core.sheet import SheetRow, render_consolidated_sheet, sheet_rows
from core.status import AuditEntry, IllegalTransitionError, transition
from obs.log_safe import log_event, pseudonymize_user

#: Environment variable holding the extraction queue URL. Read at call time so a
#: deployment (or a test) can set it without reimporting. Used by the reprocess
#: route to re-enqueue extraction for a ``failed`` Bill_Record (Requirement 19.4).
EXTRACT_QUEUE_URL_ENV: str = "EXTRACT_QUEUE_URL"

#: The JSON content type used on every response body this handler emits.
_JSON_CONTENT_TYPE: str = "application/json"

#: The content type of an on-the-fly rendered Consolidated_Sheet (task 11.3). The
#: ``GET /sheet`` route returns the CSV text directly as the body under this type
#: rather than JSON-encoding it (Requirement 16.2).
_CSV_CONTENT_TYPE: str = "text/csv"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class UnauthorizedError(Exception):
    """Raised when a request carries no validated Cognito JWT ``sub`` claim.

    The Cognito JWT authorizer on the HTTP API rejects unauthenticated requests
    before they reach this Lambda, so in production every invocation carries a
    ``sub``. This guard is defence in depth: if the claim is somehow absent we
    refuse the request rather than fall back to any other identity source
    (Requirement 20.1).
    """


# ---------------------------------------------------------------------------
# Identity — the single source of ``user_id`` (Requirements 20.1, 20.2)
# ---------------------------------------------------------------------------


def caller_id(event: Mapping[str, Any]) -> str:
    """Return the caller's ``user_id`` from the validated JWT ``sub`` claim.

    Reads ``event.requestContext.authorizer.jwt.claims.sub`` and nothing else.
    A path, query-string, or body value is **never** consulted, so a caller can
    only ever act on their own partition (Requirements 20.1, 20.2). Raises
    :class:`UnauthorizedError` when the claim is missing.
    """
    sub = (
        event.get("requestContext", {})
        .get("authorizer", {})
        .get("jwt", {})
        .get("claims", {})
        .get("sub")
    )
    if not sub:
        raise UnauthorizedError("request carries no validated JWT sub claim")
    return str(sub)


# ---------------------------------------------------------------------------
# Request parsing (API Gateway HTTP API v2 / Lambda proxy)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    """A parsed, auth-scoped HTTP API v2 request handed to a route handler.

    ``user_id`` is the validated JWT ``sub`` (see :func:`caller_id`), never a
    client-supplied value. ``path_params`` are extracted from the matched route
    template, ``query`` is the (flattened) query string, and ``body`` is the
    parsed JSON payload (``None`` when the request had no body).
    """

    method: str
    path: str
    path_params: Mapping[str, str]
    query: Mapping[str, str]
    body: Any
    user_id: str


@dataclass(frozen=True)
class Deps:
    """The adapter dependencies a route handler may use.

    Injected by :func:`handle` (real adapters) or by a test (fakes / moto-backed
    adapters), so route handlers stay pure of construction concerns.
    """

    repo: BillRepository
    objects: ObjectStore


def _http_method(event: Mapping[str, Any]) -> str:
    """Return the request method from the v2 ``requestContext.http.method``."""
    return (
        event.get("requestContext", {}).get("http", {}).get("method")
        or event.get("httpMethod")
        or ""
    ).upper()


def _http_path(event: Mapping[str, Any]) -> str:
    """Return the request path from the v2 event.

    Prefers ``requestContext.http.path`` and falls back to ``rawPath`` (both are
    populated by the HTTP API v2 proxy integration).
    """
    return (
        event.get("requestContext", {}).get("http", {}).get("path")
        or event.get("rawPath")
        or "/"
    )


def _query(event: Mapping[str, Any]) -> dict[str, str]:
    """Return the query-string parameters, defaulting to an empty mapping.

    Note: query values are informational only. They never supply identity —
    ``user_id`` always comes from :func:`caller_id` (Requirement 20.1).
    """
    return dict(event.get("queryStringParameters") or {})


class _BodyParseError(ValueError):
    """Raised when a request body is present but is not valid JSON."""


def _parse_body(event: Mapping[str, Any]) -> Any:
    """Parse the request body as JSON, honouring ``isBase64Encoded``.

    Returns ``None`` for an absent or empty body. Raises :class:`_BodyParseError`
    when a non-empty body is not valid JSON, which :func:`dispatch` maps to a
    400 response.
    """
    raw = event.get("body")
    if raw is None or raw == "":
        return None
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    try:
        return json.loads(raw)
    except (ValueError, TypeError) as err:
        raise _BodyParseError(str(err)) from err


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------


def response(
    status_code: int,
    body: Any = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a Lambda-proxy response ``{statusCode, headers, body}``.

    A ``body`` of ``None`` produces an empty string body (used for 404-not-owned
    and 204-style replies); any other value is JSON-encoded. The ``Content-Type``
    is set to ``application/json`` unless overridden in ``headers``.
    """
    final_headers: dict[str, str] = {"Content-Type": _JSON_CONTENT_TYPE}
    if headers:
        final_headers.update(headers)
    return {
        "statusCode": status_code,
        "headers": final_headers,
        "body": "" if body is None else json.dumps(body),
    }


def error(status_code: int, code: str, message: str | None = None) -> dict[str, Any]:
    """Build a JSON error response ``{"error": code, "message": ...}``."""
    payload: dict[str, Any] = {"error": code}
    if message:
        payload["message"] = message
    return response(status_code, payload)


def not_found() -> dict[str, Any]:
    """Return 404 with an **empty** body (Requirement 20.2).

    Used for a resource the caller does not own: a 403 would itself confirm the
    resource exists, so a not-owned read is indistinguishable from a genuinely
    missing one. Reused by the bill routes in task 11.2.
    """
    return response(404, None)


# ---------------------------------------------------------------------------
# Route handlers
# ---------------------------------------------------------------------------


def _presign_upload(req: Request, deps: Deps) -> dict[str, Any]:
    """POST /uploads/presign — mint a presigned upload for the caller (1.7, 20.6).

    Reads the requested file extension from the JSON body (``ext`` — or the
    ``extension`` alias) and returns the presigned POST ``{url, fields, key}``.
    The object key is pinned by the adapter to ``uploads/{sub}/{ulid}{ext}`` so
    the caller can only write within their own prefix (1.7, 20.6). An extension
    outside the accepted media-type set yields 400 ``unsupported_media_type``.
    """
    body = req.body if isinstance(req.body, Mapping) else {}
    ext = body.get("ext") or body.get("extension")
    if not isinstance(ext, str) or not ext.strip():
        return error(400, "missing_extension", "a file extension is required")

    try:
        presigned = deps.objects.presign_put(req.user_id, ext.strip())
    except UnsupportedExtensionError as err:
        return error(400, "unsupported_media_type", str(err))

    log_event(stage="api", status="presigned", user=pseudonymize_user(req.user_id))
    return response(200, presigned)


def _settings_to_json(settings: UserSettings) -> dict[str, Any]:
    """Render :class:`UserSettings` as the JSON body of a settings response."""
    return {
        "user_id": settings.user_id,
        "time_zone": settings.time_zone,
        "reporting_currencies": list(settings.reporting_currencies),
        "notification_email": settings.notification_email,
        "increase_threshold_pct": settings.increase_threshold_pct,
    }


def _get_settings(req: Request, deps: Deps) -> dict[str, Any]:
    """GET /settings — return the caller's User_Settings.

    When the caller has never stored settings, a default record is returned
    (``Asia/Kolkata``, ``["INR"]``, 25% threshold) so the Web_App always has a
    usable configuration to render.
    """
    settings = deps.repo.get_settings(req.user_id) or UserSettings(user_id=req.user_id)
    return response(200, _settings_to_json(settings))


def _put_settings(req: Request, deps: Deps) -> dict[str, Any]:
    """PUT /settings — upsert the caller's User_Settings.

    ``user_id`` is taken only from the JWT ``sub`` (Requirement 20.1); any
    ``user_id`` in the body is ignored. Absent fields keep their existing (or
    default) value, so a partial update is a merge. Validates the time zone,
    the non-empty reporting-currency list, and the integer Increase_Threshold,
    returning 400 with a specific error code on any invalid field.
    """
    body = req.body
    if not isinstance(body, Mapping):
        return error(400, "invalid_body", "a JSON object body is required")

    existing = deps.repo.get_settings(req.user_id) or UserSettings(user_id=req.user_id)

    time_zone = body.get("time_zone", existing.time_zone)
    if not isinstance(time_zone, str) or not time_zone.strip():
        return error(400, "invalid_time_zone", "time_zone must be a non-empty string")

    currencies = body.get("reporting_currencies", list(existing.reporting_currencies))
    if (
        not isinstance(currencies, list)
        or not currencies
        or not all(isinstance(c, str) and c.strip() for c in currencies)
    ):
        return error(
            400,
            "invalid_reporting_currencies",
            "reporting_currencies must be a non-empty list of currency codes",
        )

    email = body.get("notification_email", existing.notification_email)
    if email is not None and not isinstance(email, str):
        return error(400, "invalid_notification_email", "notification_email must be a string")

    raw_threshold = body.get("increase_threshold_pct", existing.increase_threshold_pct)
    try:
        threshold = int(raw_threshold)
    except (TypeError, ValueError):
        return error(
            400, "invalid_increase_threshold", "increase_threshold_pct must be an integer"
        )

    settings = UserSettings(
        user_id=req.user_id,  # always the JWT sub, never a body value (20.1)
        time_zone=time_zone.strip(),
        reporting_currencies=tuple(c.strip() for c in currencies),
        notification_email=email,
        increase_threshold_pct=threshold,
    )
    deps.repo.put_settings(settings)
    log_event(stage="api", status="settings_updated", user=pseudonymize_user(req.user_id))
    return response(200, _settings_to_json(settings))


# ---------------------------------------------------------------------------
# Bill routes (task 11.2) — helpers
# ---------------------------------------------------------------------------

#: The correctable fields whose values are calendar dates. A Correction to one of
#: these arrives as an ISO ``YYYY-MM-DD`` string in the JSON body and is parsed to
#: a :class:`datetime.date` before storage so it merges into ``ExtractedFields``
#: and feeds the Month_Assigner exactly like a machine-extracted date.
_DATE_CORRECTION_FIELDS: frozenset[str] = frozenset(
    {"billing_period_start", "billing_period_end", "purchase_date", "due_date"}
)

#: The date-valued Correction fields the Month_Assigner reads when deriving the
#: Expense_Month (Requirement 5.2, 5.3, 5.4). A Correction to one of these — or to
#: ``expense_month`` itself — triggers an Expense_Month recompute (Requirement 14.4).
_MONTH_SOURCE_FIELDS: frozenset[str] = frozenset(
    {"billing_period_end", "purchase_date"}
)

#: Lazily-created, process-wide SQS client for the reprocess re-enqueue. Created on
#: first use so importing this module never requires AWS credentials; a test may
#: monkeypatch :data:`_SQS` (or :func:`_sqs_client`) to avoid any AWS access.
_SQS: Any | None = None


class _CorrectionValueError(ValueError):
    """Raised when a Correction value cannot be coerced to the field's type."""


def _sqs_client() -> Any:
    """Return the process-wide SQS client, created on first use (warm reuse)."""
    global _SQS
    if _SQS is None:
        import boto3

        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        _SQS = boto3.client("sqs", region_name=region)
    return _SQS


def _enqueue_extract(user_id: str, bill_id: str) -> None:
    """Re-enqueue extraction for a Bill_Record on the extract queue (19.4).

    The message body matches what :mod:`handlers.extract_handler` expects
    (``{"user_id", "bill_id"}``). Raises when ``EXTRACT_QUEUE_URL`` is unset so a
    misconfiguration surfaces rather than silently dropping the reprocess.
    """
    queue_url = os.environ.get(EXTRACT_QUEUE_URL_ENV)
    if not queue_url:
        raise RuntimeError(f"{EXTRACT_QUEUE_URL_ENV} is not configured")
    _sqs_client().send_message(
        QueueUrl=queue_url,
        MessageBody=json.dumps({"user_id": user_id, "bill_id": bill_id}),
    )


def _iso(value: Any) -> Any:
    """Render a ``date``/``datetime`` as an ISO string; pass anything else through."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _json_scalar(value: Any) -> Any:
    """Coerce a stored DynamoDB scalar to a JSON-serializable value.

    ``Decimal`` (how DynamoDB returns numbers) becomes ``int`` when integral and
    ``float`` otherwise; dates render as ISO strings. Used for raw Audit_Log items.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        integral = int(value)
        return integral if value == integral else float(value)
    return _iso(value)


def _effective_date_field(rec: BillRecord, name: str) -> date | None:
    """Return the effective value of a date field, with a Correction winning (14.2)."""
    if name in rec.corrections:
        return rec.corrections[name]
    return getattr(rec.fields, name)


def _bill_to_json(rec: BillRecord) -> dict[str, Any]:
    """Render a :class:`BillRecord` as the JSON body of a bill response.

    Reports *effective* values (a stored Correction wins over the machine-extracted
    value, Requirement 14.2) and the recorded ``reason`` so a ``failed`` record is
    returned with its error reason (Requirement 19.3). Dates are ISO strings.
    """
    f = rec.fields
    return {
        "bill_id": rec.bill_id,
        "user_id": rec.user_id,
        "status": rec.status.value,
        "document_type": f.document_type.value,
        "biller_name": rec.biller_name,
        "bill_number": f.bill_number,
        "billing_period_start": _iso(_effective_date_field(rec, "billing_period_start")),
        "billing_period_end": _iso(_effective_date_field(rec, "billing_period_end")),
        "due_date": _iso(_effective_date_field(rec, "due_date")),
        "purchase_date": _iso(_effective_date_field(rec, "purchase_date")),
        "currency": rec.currency,
        "amount_minor": rec.amount_minor,
        "paid_flag": f.paid_flag,
        "category": rec.effective_category,
        "category_confidence": rec.category_confidence,
        "expense_month": rec.expense_month,
        "month_rule": rec.month_rule.value if rec.month_rule else None,
        "field_confidences": dict(rec.field_confidences),
        "low_confidence_fields": list(rec.low_confidence_fields),
        "corrections": {k: _iso(v) for k, v in rec.corrections.items()},
        "anomaly_flags": list(rec.anomaly_flags),
        "duplicate_of": rec.duplicate_of,
        "reason": rec.reason,
        "attempts": rec.attempts,
        "late_arrival": rec.late_arrival,
        "object_keys": list(rec.object_keys),
        "uploaded_at": _iso(rec.uploaded_at),
        "created_at": _iso(rec.created_at),
        "updated_at": _iso(rec.updated_at),
    }


def _audit_to_json(item: Mapping[str, Any]) -> dict[str, Any]:
    """Render one raw Audit_Log item as JSON, dropping single-table key columns."""
    return {
        key: _json_scalar(value)
        for key, value in item.items()
        if key not in ("PK", "SK", "entity")
    }


def _actor(user_id: str) -> str:
    """The Audit_Log ``actor`` string for a User-initiated change (design.md)."""
    return f"user:{user_id}"


def _load_owned(req: "Request", deps: "Deps") -> BillRecord | None:
    """Load the path's Bill_Record scoped to the caller, or ``None`` if not owned.

    The repository query is pinned to ``USER#{caller}``, so a Bill_Record owned by
    another User is simply not found — a not-owned read is indistinguishable from a
    genuinely missing one, which is exactly the 404-empty-body contract (20.2).
    """
    return deps.repo.get_bill(req.user_id, req.path_params["bill_id"])


def _parse_correction_value(field: str, value: Any) -> Any:
    """Coerce a raw JSON Correction ``value`` to the field's stored type.

    Date fields accept an ISO ``YYYY-MM-DD`` string (parsed to :class:`date`);
    ``amount`` is coerced to an integer Amount_Minor. Any malformed value raises
    :class:`_CorrectionValueError`, which the route maps to a 400.
    """
    if field in _DATE_CORRECTION_FIELDS:
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            try:
                return date.fromisoformat(value)
            except ValueError as err:
                raise _CorrectionValueError(
                    f"{field} must be an ISO date (YYYY-MM-DD)"
                ) from err
        raise _CorrectionValueError(f"{field} must be an ISO date (YYYY-MM-DD)")
    if field == "amount":
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise _CorrectionValueError("amount must be an integer minor-unit value")
        try:
            return int(value)
        except (TypeError, ValueError) as err:
            raise _CorrectionValueError(
                "amount must be an integer minor-unit value"
            ) from err
    return value


# ---------------------------------------------------------------------------
# Bill routes (task 11.2) — handlers
# ---------------------------------------------------------------------------


def _list_bills(req: "Request", deps: "Deps") -> dict[str, Any]:
    """GET /bills?period=&status= — list the caller's Bill_Records.

    Returns every Bill_Record of the caller (scoped by ``user_id``), optionally
    narrowed to a single Expense_Month (``period=YYYY-MM``) and/or a ``status``.
    Filtering is applied over the caller's own partition only, so no other User's
    record can ever appear (Requirement 20.2, 20.3).
    """
    bills = deps.repo.query_user(req.user_id)

    raw_period = req.query.get("period")
    if raw_period:
        # A single month, an inclusive ``start..end`` range, or ``all`` — parsed by
        # the canonical parser (16.1) and applied with ReportingPeriod.contains so
        # the /bills filter behaves exactly like /totals and /sheet. An invalid
        # value yields 400 ``invalid_reporting_period`` (16.3).
        _settings, tz = _caller_context(deps, req.user_id)
        try:
            period = parse_period(raw_period, datetime.now(tz).strftime("%Y-%m"))
        except InvalidReportingPeriod as err:
            return error(400, "invalid_reporting_period", str(err))
        bills = [
            b
            for b in bills
            if b.expense_month is not None and period.contains(b.expense_month)
        ]

    status = req.query.get("status")
    if status:
        bills = [b for b in bills if b.status.value == status]

    return response(200, {"bills": [_bill_to_json(b) for b in bills]})


def _get_bill(req: "Request", deps: "Deps") -> dict[str, Any]:
    """GET /bills/{bill_id} — one Bill_Record, or 404 empty when not owned (20.2)."""
    rec = _load_owned(req, deps)
    if rec is None:
        return not_found()
    return response(200, _bill_to_json(rec))


def _patch_bill(req: "Request", deps: "Deps") -> dict[str, Any]:
    """PATCH /bills/{bill_id} — apply a Correction (Requirement 14).

    Body: ``{"field": <correctable field>, "value": <new value>}``. The Correction
    is stored via :func:`core.models.apply_correction` so it wins on every later
    read (14.2). When the corrected field is a date the Month_Assigner uses or is
    ``expense_month``, the Expense_Month is recomputed with the Requirement 5
    cascade — a direct ``expense_month`` Correction is retained verbatim (14.4,
    14.5). When every recorded low-confidence field has now been corrected, the
    record is confirmed out of review (13.4). The Correction (and any Status change)
    is appended to the Audit_Log (14.7) and the pending sheet version is bumped so
    the Sheet_Set regenerates (14.8).
    """
    rec = _load_owned(req, deps)
    if rec is None:
        return not_found()

    body = req.body
    if not isinstance(body, Mapping) or "field" not in body or "value" not in body:
        return error(400, "invalid_body", "'field' and 'value' are required")

    field = body["field"]
    if not isinstance(field, str) or field not in CORRECTABLE_FIELDS:
        return error(400, "invalid_correction_field", f"field {field!r} is not correctable")

    try:
        value = _parse_correction_value(field, body["value"])
    except _CorrectionValueError as err:
        return error(400, "invalid_correction_value", str(err))

    actor = _actor(req.user_id)
    now = datetime.now(timezone.utc)

    try:
        new_rec, correction_entry = apply_correction(rec, field, value, actor, now)
    except InvalidCorrectionFieldError as err:
        return error(400, "invalid_correction_field", str(err))

    # Expense_Month recompute (Requirement 14.4) or direct retention (14.5).
    if field == "expense_month":
        new_rec = replace(new_rec, expense_month=value, month_rule=MonthRule.CORRECTION)
    elif field in _MONTH_SOURCE_FIELDS:
        settings = deps.repo.get_settings(req.user_id) or UserSettings(user_id=req.user_id)
        tz = ZoneInfo(settings.time_zone)
        merged = merge_corrections(new_rec.fields, new_rec.corrections)
        corrected_month = new_rec.corrections.get("expense_month")
        uploaded_at = new_rec.uploaded_at or now
        assignment = assign_expense_month(merged, uploaded_at, tz, corrected_month)
        new_rec = replace(
            new_rec, expense_month=assignment.month, month_rule=assignment.rule
        )

    # Confirm out of review once every recorded low-confidence field is corrected
    # (Requirement 13.4). Guarded on the record having been in review for low
    # confidence so an unrelated Correction never force-confirms a record.
    status_entry: AuditEntry | None = None
    if (
        rec.low_confidence_fields
        and new_rec.status == Status.NEEDS_REVIEW
        and is_review_resolved(new_rec)
    ):
        new_rec, status_entry = transition(
            new_rec, Status.CONFIRMED, reason="review_resolved", actor=actor
        )

    deps.repo.update_bill(new_rec)
    deps.repo.append_audit(req.user_id, correction_entry)
    if status_entry is not None:
        deps.repo.append_audit(req.user_id, status_entry, seq=2)
    deps.repo.bump_pending_version(req.user_id)

    return response(200, _bill_to_json(new_rec))


def _delete_bill(req: "Request", deps: "Deps") -> dict[str, Any]:
    """DELETE /bills/{bill_id} — soft delete, idempotent (Requirement 15).

    Routes the Status change through :func:`core.status.transition` to ``deleted``
    (15.1). A second delete is a no-op: the record stays ``deleted`` and every total
    is left unchanged (15.5) — no audit entry, no version bump, no key release. On a
    genuine delete the owning Duplicate_Key claim is released so a future upload of
    the same bill is not wrongly flagged, the deletion is appended to the Audit_Log
    (15.4), and the pending sheet version is bumped.
    """
    rec = _load_owned(req, deps)
    if rec is None:
        return not_found()

    moved, entry = transition(rec, Status.DELETED, reason="user_deleted", actor=_actor(req.user_id))

    if entry is None:
        # Idempotent second delete (deleted -> deleted): change nothing (15.5).
        return response(200, _bill_to_json(moved))

    deps.repo.update_bill(moved)

    # Release the Duplicate_Key claim only for a record that could own it (a
    # suspected_duplicate never claimed the key, so releasing would wrongly free
    # the original owner's claim).
    if rec.duplicate_of is None:
        deps.repo.release_duplicate_key(
            req.user_id, duplicate_key_hash(duplicate_key(rec))
        )

    deps.repo.append_audit(req.user_id, entry)
    deps.repo.bump_pending_version(req.user_id)

    return response(200, _bill_to_json(moved))


def _delete_bill_object(req: "Request", deps: "Deps") -> dict[str, Any]:
    """DELETE /bills/{bill_id}/object — hard-delete the stored image, keep the record (15.6).

    Deletes every stored S3 object of the Bill_Record from the uploads bucket and
    clears the object keys, while the Bill_Record itself is retained. The removal is
    appended to the Audit_Log and the pending sheet version is bumped.
    """
    rec = _load_owned(req, deps)
    if rec is None:
        return not_found()

    for object_key in rec.object_keys:
        deps.objects.delete_object(object_key)

    updated = replace(rec, object_keys=(), updated_at=datetime.now(timezone.utc))
    deps.repo.update_bill(updated)

    entry = AuditEntry(
        bill_id=rec.bill_id,
        action="object_delete",
        field="object_keys",
        previous=", ".join(rec.object_keys),
        next="",
        actor=_actor(req.user_id),
        reason=None,
        at=updated.updated_at or datetime.now(timezone.utc),
    )
    deps.repo.append_audit(req.user_id, entry)
    deps.repo.bump_pending_version(req.user_id)

    return response(200, _bill_to_json(updated))


def _resolve_duplicate(req: "Request", deps: "Deps") -> dict[str, Any]:
    """POST /bills/{bill_id}/resolve-duplicate — resolve a suspected duplicate (6.4, 6.5).

    Body ``{"distinct": true|false}``: ``true`` confirms the Bill_Record as a
    distinct Bill (Status ``confirmed``, cleared duplicate marker, included in
    totals — 6.4); ``false`` marks it a repeat of an existing Bill (Status
    ``deleted`` — 6.5). The change is audited and the pending sheet version bumped.
    """
    rec = _load_owned(req, deps)
    if rec is None:
        return not_found()

    body = req.body
    if not isinstance(body, Mapping) or not isinstance(body.get("distinct"), bool):
        return error(400, "invalid_body", "'distinct' boolean is required")

    distinct = body["distinct"]
    target = Status.CONFIRMED if distinct else Status.DELETED
    reason = "resolved_distinct" if distinct else "resolved_duplicate"

    try:
        moved, entry = transition(rec, target, reason=reason, actor=_actor(req.user_id))
    except IllegalTransitionError as err:
        return error(409, "invalid_status_transition", str(err))

    if distinct:
        # Include a distinct Bill in totals: drop the duplicate marker/flag (6.4).
        moved = replace(
            moved,
            duplicate_of=None,
            anomaly_flags=tuple(
                flag for flag in moved.anomaly_flags if flag != "suspected_duplicate"
            ),
        )

    deps.repo.update_bill(moved)
    if entry is not None:
        deps.repo.append_audit(req.user_id, entry)
    deps.repo.bump_pending_version(req.user_id)

    return response(200, _bill_to_json(moved))


def _reprocess_bill(req: "Request", deps: "Deps") -> dict[str, Any]:
    """POST /bills/{bill_id}/reprocess — re-run a failed Bill_Record (19.4).

    Moves a ``failed`` Bill_Record back to ``processing`` (rejecting the transition
    for any other Status with 409), resets the attempt counter, re-enqueues
    extraction on the extract queue, audits the change, and bumps the pending sheet
    version.
    """
    rec = _load_owned(req, deps)
    if rec is None:
        return not_found()

    try:
        moved, entry = transition(
            rec, Status.PROCESSING, reason="reprocess", actor=_actor(req.user_id)
        )
    except IllegalTransitionError:
        return error(
            409, "invalid_status_transition", "only a failed record can be reprocessed"
        )

    moved = replace(moved, attempts=0)
    deps.repo.update_bill(moved)
    if entry is not None:
        deps.repo.append_audit(req.user_id, entry)

    _enqueue_extract(req.user_id, rec.bill_id)
    deps.repo.bump_pending_version(req.user_id)

    return response(200, _bill_to_json(moved))


def _get_bill_audit(req: "Request", deps: "Deps") -> dict[str, Any]:
    """GET /bills/{bill_id}/audit — the Audit_Log entries of a Bill_Record (22.6).

    Returns 404 with an empty body when the Bill_Record is not owned by the caller
    (20.2) before returning any audit content.
    """
    rec = _load_owned(req, deps)
    if rec is None:
        return not_found()

    entries = deps.repo.query_audit(req.user_id, rec.bill_id)
    return response(200, {"audit": [_audit_to_json(item) for item in entries]})


# ---------------------------------------------------------------------------
# Totals and sheet routes (task 11.3) — Reporting_Period parsing (Requirement 16)
# ---------------------------------------------------------------------------
#
# The Reporting_Period parser lives in :mod:`core.period` as the single source of
# truth (task 18.3). :func:`core.period.parse_period` accepts a single ``YYYY-MM``
# month, an inclusive ``start..end`` range, or the literal ``all`` (16.1), defaults
# an omitted value to the caller's current Expense_Month (16.6), and raises
# :class:`core.period.InvalidReportingPeriod` — which every route maps to HTTP 400
# ``invalid_reporting_period`` (16.3).


def _caller_context(deps: "Deps", user_id: str) -> tuple[UserSettings, ZoneInfo]:
    """Return the caller's User_Settings and the time zone to reckon "now" in.

    Uses the stored User_Settings time zone when the caller has settings; when
    there are none, falls back to default settings and UTC (task 11.3 note:
    "current month" is derived from the caller's time zone if available else UTC).
    """
    stored = deps.repo.get_settings(user_id)
    if stored is not None:
        try:
            return stored, ZoneInfo(stored.time_zone)
        except Exception:  # noqa: BLE001 — an unknown tz falls back to UTC
            return stored, ZoneInfo("UTC")
    return UserSettings(user_id=user_id), ZoneInfo("UTC")


def _pct_to_json(pct: "Decimal | Literal['new'] | None") -> float | str | None:
    """Render a Category_Delta percentage for JSON (Requirement 10.6).

    A numeric one-decimal :class:`~decimal.Decimal` becomes a ``float``; the
    literal ``"new"`` passes through; ``None`` (both sides zero) becomes ``null``.
    """
    if pct is None:
        return None
    if isinstance(pct, Decimal):
        return float(pct)
    return pct


def _anomaly_to_json(a: Anomaly) -> dict[str, Any]:
    """Serialize one :class:`~core.aggregate.Anomaly` to its JSON shape.

    Shared by :func:`_aggregate_to_json` (the ``anomalies`` field of ``GET
    /totals``) and the ``GET /anomalies`` route so the Anomaly_Flag set is
    represented identically wherever the API surfaces it (Requirements 11.5,
    16.5). ``flag`` is one of ``missing_expected_bill`` / ``unusual_increase`` /
    ``suspected_duplicate``; the ``category`` / ``biller`` / ``bill_id`` fields
    identify what the flag refers to and are ``None`` when not applicable.
    """
    return {
        "flag": a.flag,
        "month": a.month,
        "currency": a.currency,
        "category": a.category,
        "biller": a.biller,
        "bill_id": a.bill_id,
        "detail": a.detail,
    }


def _aggregate_to_json(agg: AggregateSet) -> dict[str, Any]:
    """Serialize an :class:`AggregateSet` to a JSON-friendly totals payload (16.5).

    The tuple-keyed maps (Category_Subtotals, Month_Totals, Category_Deltas) are
    flattened to sorted lists of objects so the JSON is stable and every key
    component (month, currency, category) is an explicit field. Every monetary
    value stays an integer count of minor units (Requirement 9.1). The needs-review
    count is the total over the requested Reporting_Period (Requirement 13.3).
    """
    return {
        "months": list(agg.months),
        "month_totals": [
            {"month": month, "currency": currency, "amount": amount}
            for (month, currency), amount in sorted(agg.month_totals.items())
        ],
        "category_subtotals": [
            {
                "month": month,
                "currency": currency,
                "category": category,
                "amount": amount,
            }
            for (month, currency, category), amount in sorted(
                agg.category_subtotals.items()
            )
        ],
        "category_deltas": [
            {
                "month": month,
                "currency": currency,
                "category": category,
                "delta_minor": delta.delta_minor,
                "pct": _pct_to_json(delta.pct),
            }
            for (month, currency, category), delta in sorted(agg.deltas.items())
        ],
        "grand_totals": [
            {"currency": currency, "amount": amount}
            for currency, amount in sorted(agg.grand_totals.items())
        ],
        "anomalies": [_anomaly_to_json(a) for a in agg.anomalies],
        "needs_review_count": sum(agg.needs_review_count.values()),
    }


def _get_totals(req: "Request", deps: "Deps") -> dict[str, Any]:
    """GET /totals?period= — the Aggregate_Set of a Reporting_Period (13.3, 16.5).

    Runs :func:`core.aggregate.aggregate` over the caller's own Bill_Records
    (``query_user`` — never another User's, Requirement 20.3) restricted to the
    requested Reporting_Period, and returns the Month_Totals, Category_Subtotals,
    Category_Deltas, Grand_Totals, Anomaly_Flags, and the needs-review count for
    that period. The period defaults to the caller's current Expense_Month when
    omitted (16.6); an invalid period yields 400 ``invalid_reporting_period`` (16.3).
    """
    settings, tz = _caller_context(deps, req.user_id)
    now = datetime.now(tz)
    try:
        period = parse_period(req.query.get("period"), now.strftime("%Y-%m"))
    except InvalidReportingPeriod as err:
        return error(400, "invalid_reporting_period", str(err))

    records = deps.repo.query_user(req.user_id)
    agg = aggregate(records, settings, now.date(), period)
    return response(200, _aggregate_to_json(agg))


def _get_anomalies(req: "Request", deps: "Deps") -> dict[str, Any]:
    """GET /anomalies?period= — the Anomaly_Flag set of a Reporting_Period (11.5).

    Runs :func:`core.aggregate.aggregate` over the caller's own Bill_Records
    (``query_user`` — never another User's, Requirement 20.3) restricted to the
    requested Reporting_Period and returns just the Anomaly_Flag set for that
    period as ``{"anomalies": [...]}``. Each anomaly is serialized by the same
    :func:`_anomaly_to_json` helper the ``anomalies`` field of ``GET /totals``
    uses, so the two routes are byte-for-byte consistent (11.5). The period
    defaults to the caller's current Expense_Month when omitted (16.6); an invalid
    period yields 400 ``invalid_reporting_period`` (16.3).
    """
    settings, tz = _caller_context(deps, req.user_id)
    now = datetime.now(tz)
    try:
        period = parse_period(req.query.get("period"), now.strftime("%Y-%m"))
    except InvalidReportingPeriod as err:
        return error(400, "invalid_reporting_period", str(err))

    records = deps.repo.query_user(req.user_id)
    agg = aggregate(records, settings, now.date(), period)
    return response(200, {"anomalies": [_anomaly_to_json(a) for a in agg.anomalies]})


def _empty_grand_total_rows(settings: UserSettings) -> list[SheetRow]:
    """The header-only sheet's single zero ``GRAND_TOTAL`` row (Requirement 16.4).

    When a Reporting_Period holds no Bill_Record the sheet still carries a
    ``GRAND_TOTAL`` row with amount 0 in the first Reporting_Currency, so a reader
    always sees an explicit zero rather than a bare header.
    """
    currency = settings.reporting_currencies[0]
    return [
        SheetRow(
            record_type="GRAND_TOTAL",
            expense_month="",
            date="",
            biller="",
            category="",
            currency=currency,
            amount=format_minor(0, currency),
            status="",
            note="",
        )
    ]


def _get_sheet(req: "Request", deps: "Deps") -> dict[str, Any]:
    """GET /sheet?period= — the Consolidated_Sheet for a Reporting_Period (16.2).

    ``period=all`` returns a presigned GET URL for the published
    ``sheets/{user_id}/expenses.csv`` as ``{"url": ...}``. Any narrower period is
    rendered on the fly: the caller's Bill_Records are restricted to the period's
    Expense_Months, aggregated, and serialized to CSV returned directly with a
    ``text/csv`` content type (16.2). A period that holds no Bill_Record still
    returns the header row and a zero ``GRAND_TOTAL`` for the first Reporting_
    Currency (16.4); an invalid period yields 400 ``invalid_reporting_period`` (16.3).
    """
    raw = req.query.get("period")
    if raw is not None and raw.strip().lower() == "all":
        url = deps.objects.presign_get(f"sheets/{req.user_id}/expenses.csv")
        return response(200, {"url": url})

    settings, tz = _caller_context(deps, req.user_id)
    now = datetime.now(tz)
    try:
        period = parse_period(raw, now.strftime("%Y-%m"))
    except InvalidReportingPeriod as err:
        return error(400, "invalid_reporting_period", str(err))

    records = deps.repo.query_user(req.user_id)
    restricted = [
        rec
        for rec in records
        if rec.expense_month is not None and period.contains(rec.expense_month)
    ]

    if not restricted:
        rows = _empty_grand_total_rows(settings)
    else:
        agg = aggregate(restricted, settings, now.date(), period)
        rows = sheet_rows(restricted, agg)

    csv_text = render_consolidated_sheet(rows)
    return {
        "statusCode": 200,
        "headers": {"Content-Type": _CSV_CONTENT_TYPE},
        "body": csv_text,
    }


# ---------------------------------------------------------------------------
# Route table — the extension point for tasks 11.2 / 11.3
# ---------------------------------------------------------------------------


#: A route handler takes the parsed :class:`Request` and the adapter
#: :class:`Deps` and returns a Lambda-proxy response dict.
RouteHandler = Callable[[Request, Deps], dict[str, Any]]


@dataclass(frozen=True)
class Route:
    """One entry in the route table: an HTTP method, a path template, a handler.

    ``template`` is an HTTP API path template with ``{name}`` segments, e.g.
    ``/bills/{bill_id}``. :func:`_match_template` binds each ``{name}`` to the
    corresponding path segment and exposes it on :attr:`Request.path_params`.
    """

    method: str
    template: str
    handler: RouteHandler


#: The route table. Tasks 11.2 (bill routes) and 11.3 (totals / sheet routes)
#: extend the API by appending :class:`Route` entries here — nothing else in the
#: dispatch path needs to change.
ROUTES: list[Route] = [
    Route("POST", "/uploads/presign", _presign_upload),
    Route("GET", "/settings", _get_settings),
    Route("PUT", "/settings", _put_settings),
    # Bill routes (task 11.2).
    Route("GET", "/bills", _list_bills),
    Route("GET", "/bills/{bill_id}", _get_bill),
    Route("PATCH", "/bills/{bill_id}", _patch_bill),
    Route("DELETE", "/bills/{bill_id}", _delete_bill),
    Route("DELETE", "/bills/{bill_id}/object", _delete_bill_object),
    Route("POST", "/bills/{bill_id}/resolve-duplicate", _resolve_duplicate),
    Route("POST", "/bills/{bill_id}/reprocess", _reprocess_bill),
    Route("GET", "/bills/{bill_id}/audit", _get_bill_audit),
    # Totals and sheet routes (task 11.3).
    Route("GET", "/totals", _get_totals),
    Route("GET", "/sheet", _get_sheet),
    # Anomalies route (task 15.3) — the Anomaly_Flag set of a Reporting_Period (11.5).
    Route("GET", "/anomalies", _get_anomalies),
]


def _match_template(template: str, path: str) -> dict[str, str] | None:
    """Match a request ``path`` against a route ``template``.

    Returns the bound path parameters (``{}`` when the template has none) on a
    match, or ``None`` when the segment counts differ or a literal segment does
    not match. ``{name}`` segments bind to the URL-decoded path segment.
    """
    t_parts = [seg for seg in template.strip("/").split("/") if seg != ""]
    p_parts = [seg for seg in path.strip("/").split("/") if seg != ""]
    if len(t_parts) != len(p_parts):
        return None

    params: dict[str, str] = {}
    for t_seg, p_seg in zip(t_parts, p_parts):
        if t_seg.startswith("{") and t_seg.endswith("}"):
            params[t_seg[1:-1]] = unquote(p_seg)
        elif t_seg != p_seg:
            return None
    return params


def _resolve_route(method: str, path: str) -> tuple[Route, dict[str, str]] | None:
    """Return the first matching route and its bound path params, or ``None``."""
    for route in ROUTES:
        if route.method != method:
            continue
        params = _match_template(route.template, path)
        if params is not None:
            return route, params
    return None


# ---------------------------------------------------------------------------
# Dispatch and Lambda entry point
# ---------------------------------------------------------------------------


def dispatch(event: Mapping[str, Any], deps: Deps) -> dict[str, Any]:
    """Route one HTTP API v2 event to its handler and return a proxy response.

    Order of operations:

    1. Resolve the caller's ``user_id`` from the JWT ``sub`` (401 if absent).
    2. Match ``(method, path)`` against :data:`ROUTES` (404 if none matches).
    3. Parse the JSON body (400 on malformed JSON).
    4. Invoke the matched handler with a fully parsed, auth-scoped
       :class:`Request`.

    Identity is resolved once, up front, from the JWT only (Requirement 20.1);
    handlers receive it on the :class:`Request` and never re-derive it from the
    path, query, or body.
    """
    try:
        user_id = caller_id(event)
    except UnauthorizedError:
        return error(401, "unauthorized", "missing or invalid credentials")

    method = _http_method(event)
    path = _http_path(event)

    resolved = _resolve_route(method, path)
    if resolved is None:
        return not_found()
    route, path_params = resolved

    try:
        body = _parse_body(event)
    except _BodyParseError:
        return error(400, "invalid_json", "request body is not valid JSON")

    request = Request(
        method=method,
        path=path,
        path_params=path_params,
        query=_query(event),
        body=body,
        user_id=user_id,
    )
    return route.handler(request, deps)


def handle(event: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Lambda entry point for the API_Service.

    Constructs the real adapters and delegates to :func:`dispatch`. All routing,
    auth-scoping, and error handling live in :func:`dispatch` so the flow is unit
    testable without a Lambda runtime.
    """
    deps = Deps(repo=BillRepository(), objects=ObjectStore())
    return dispatch(event, deps)
