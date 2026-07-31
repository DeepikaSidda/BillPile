"""Privacy-safe structured logging and metric emission.

This module is the **only** sanctioned logging and metric entry point for the
receipt-to-spreadsheet pipeline (design.md, "Logs"). It exists to make
Requirement 20.7 structural rather than a rule someone has to remember: Bill
amounts, biller names, and raw User identifiers are *simply not parameters it
accepts*. A caller cannot log a biller name through :func:`log_event` because
``biller`` is not in the allow-list; a caller cannot log a raw ``user_id``
because that key is explicitly rejected. The only User correlator that may be
logged is a per-deployment HMAC pseudonym produced by :func:`pseudonymize_user`,
so a record can still be traced without the identifier appearing (design
decision 16, Requirement 20.7).

Metrics are emitted in the CloudWatch Embedded Metric Format (EMF) as a single
JSON line on stdout, which CloudWatch parses into metrics automatically without
a synchronous ``PutMetricData`` call. This keeps the module dependency-free — it
imports only the standard library and never ``boto3`` — so it is safe to import
from any handler.

Validates: Requirements 20.7 (Bill amounts, biller names, and User identifiers
excluded from log messages), 22.2 (metrics for uploads received, confirmed,
needs-review, failed, suspected-duplicate, and Sheet_Set regenerations), 22.3
(processing duration per pipeline stage).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
from typing import Any, Final, Mapping, TextIO

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

#: Environment variable holding the per-deployment HMAC secret used to
#: pseudonymize ``user_id`` (design decision 16). It is read at call time, not
#: import time, so a deployment (or a test) can set it without reimporting.
HMAC_SECRET_ENV: Final = "LOG_HMAC_SECRET"

#: Fallback secret used only when :data:`HMAC_SECRET_ENV` is unset. It keeps the
#: helper total (pseudonymization never crashes for want of configuration) while
#: still producing a stable digest within a process. A real deployment always
#: sets ``LOG_HMAC_SECRET``; this constant only guarantees determinism in local
#: runs and tests.
_DEFAULT_SECRET: Final = "receipt-to-spreadsheet-local-dev-secret"

#: Length, in hex characters, of the pseudonym returned by
#: :func:`pseudonymize_user`. Eight bytes of a SHA-256 HMAC is ample to trace a
#: single User's records within one deployment while staying short in a log line.
_PSEUDONYM_HEX_LEN: Final = 16

#: The EMF metric namespace for every metric this module emits.
METRIC_NAMESPACE: Final = "ReceiptToSpreadsheet"

# ---------------------------------------------------------------------------
# Log field allow-list (Requirement 20.7)
# ---------------------------------------------------------------------------

#: The complete set of keys :func:`log_event` will accept. Anything outside this
#: set is rejected. Notably absent — and rejected on purpose — are ``amount``,
#: ``biller``/``biller_name``, and the raw ``user_id``; the only User correlator
#: permitted is ``user``, which must already be a pseudonym from
#: :func:`pseudonymize_user`.
ALLOWED_LOG_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "bill_id",
        "status",
        "stage",
        "duration_ms",
        "error_code",
        "user",  # HMAC pseudonym of user_id, NEVER the raw id
    }
)

# ---------------------------------------------------------------------------
# Metric name and stage constants (Requirements 22.2, 22.3)
# ---------------------------------------------------------------------------

# Requirement 22.2 — count metrics.
METRIC_UPLOADS_RECEIVED: Final = "uploads_received"
METRIC_BILLS_CONFIRMED: Final = "bills_confirmed"
METRIC_BILLS_NEEDS_REVIEW: Final = "bills_needs_review"
METRIC_BILLS_FAILED: Final = "bills_failed"
METRIC_BILLS_SUSPECTED_DUPLICATE: Final = "bills_suspected_duplicate"
METRIC_SHEET_REGENERATIONS: Final = "sheet_regenerations"

# Requirement 22.3 — per-stage processing duration.
METRIC_STAGE_DURATION_MS: Final = "stage_duration_ms"

#: The four pipeline stages whose processing duration is reported (22.3). These
#: are the values passed as the ``stage`` dimension of the duration metric.
STAGE_EXTRACTION: Final = "extraction"
STAGE_CATEGORIZATION: Final = "categorization"
STAGE_AGGREGATION: Final = "aggregation"
STAGE_SHEET: Final = "sheet"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DisallowedLogFieldError(ValueError):
    """Raised when :func:`log_event` is given a key outside the allow-list.

    Failing loudly is deliberate: a disallowed field is almost always an
    attempt (accidental or otherwise) to log a Bill amount, a biller name, or a
    raw User identifier, which Requirement 20.7 forbids. Surfacing the mistake
    at the call site is safer than silently leaking or silently dropping it.
    """

    def __init__(self, offending: frozenset[str]) -> None:
        self.offending = offending
        allowed = ", ".join(sorted(ALLOWED_LOG_FIELDS))
        offenders = ", ".join(sorted(offending))
        super().__init__(
            f"disallowed log field(s): {offenders}. "
            f"log_event accepts only: {allowed}. "
            "Bill amounts, biller names, and raw user_id must never be logged "
            "(Requirement 20.7)."
        )


# ---------------------------------------------------------------------------
# Pseudonymization (Requirement 20.7, design decision 16)
# ---------------------------------------------------------------------------


def pseudonymize_user(user_id: str) -> str:
    """Return a short, stable HMAC-SHA256 pseudonym of ``user_id``.

    The pseudonym is deterministic for a given ``user_id`` and secret, so the
    same User always maps to the same correlator within a deployment, yet the
    raw identifier can never be recovered from a log. The secret is read from
    the :data:`HMAC_SECRET_ENV` environment variable at call time, falling back
    to :data:`_DEFAULT_SECRET` when unset so the function is always total.

    :param user_id: The raw User identifier. Coerced to ``str`` so callers may
        pass any id type without a crash.
    :returns: The first :data:`_PSEUDONYM_HEX_LEN` hex characters of the digest.
    """
    secret = os.environ.get(HMAC_SECRET_ENV, _DEFAULT_SECRET)
    digest = hmac.new(
        secret.encode("utf-8"),
        str(user_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:_PSEUDONYM_HEX_LEN]


# ---------------------------------------------------------------------------
# Structured logging (Requirement 20.7)
# ---------------------------------------------------------------------------


def log_event(*, stream: TextIO | None = None, **fields: Any) -> Mapping[str, Any]:
    """Emit one structured JSON log line, accepting only allow-listed fields.

    Every key in ``fields`` is validated against :data:`ALLOWED_LOG_FIELDS`
    before anything is written. If any key is outside the allow-list the whole
    call raises :class:`DisallowedLogFieldError` and *nothing* is emitted — a
    partial line could still leak a forbidden value, so the guard is
    all-or-nothing.

    Keys whose value is ``None`` are dropped so absent fields do not clutter the
    line. Values that are not natively JSON-serializable (for example a
    ``Status`` enum) are rendered with ``str`` via ``json.dumps(default=str)``.

    :param stream: Destination stream; defaults to ``sys.stdout`` (resolved at
        call time so test capture works).
    :param fields: The log fields. Must be a subset of
        :data:`ALLOWED_LOG_FIELDS`.
    :returns: The payload that was written, for convenient assertion in tests.
    :raises DisallowedLogFieldError: If any key is not allow-listed.
    """
    offending = frozenset(fields) - ALLOWED_LOG_FIELDS
    if offending:
        raise DisallowedLogFieldError(offending)

    payload: dict[str, Any] = {
        key: value for key, value in fields.items() if value is not None
    }
    _write_json_line(payload, stream)
    return payload


# ---------------------------------------------------------------------------
# Metrics — CloudWatch Embedded Metric Format (Requirements 22.2, 22.3)
# ---------------------------------------------------------------------------


def emit_metric(
    name: str,
    value: int | float,
    *,
    unit: str = "Count",
    dimensions: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
) -> Mapping[str, Any]:
    """Emit one metric as a CloudWatch Embedded Metric Format (EMF) JSON line.

    CloudWatch reads the ``_aws`` envelope and extracts ``value`` as a metric in
    :data:`METRIC_NAMESPACE`, so no synchronous ``PutMetricData`` call (and no
    ``boto3`` dependency) is needed. Any ``dimensions`` are declared in the EMF
    metric definition and also written as top-level members, which is what makes
    a dimension queryable in CloudWatch.

    :param name: The metric name, e.g. :data:`METRIC_UPLOADS_RECEIVED`.
    :param value: The metric value (a count, or a duration in milliseconds).
    :param unit: A CloudWatch unit; ``"Count"`` for counters,
        ``"Milliseconds"`` for durations.
    :param dimensions: Optional dimension name/value pairs, e.g.
        ``{"stage": "extraction"}``.
    :param stream: Destination stream; defaults to ``sys.stdout``.
    :returns: The EMF payload that was written, for convenient assertion.
    """
    dims = dict(dimensions or {})
    payload: dict[str, Any] = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": METRIC_NAMESPACE,
                    "Dimensions": [sorted(dims)] if dims else [[]],
                    "Metrics": [{"Name": name, "Unit": unit}],
                }
            ],
        },
        name: value,
    }
    payload.update(dims)
    _write_json_line(payload, stream)
    return payload


def emit_stage_duration(
    stage: str,
    duration_ms: int | float,
    *,
    stream: TextIO | None = None,
) -> Mapping[str, Any]:
    """Emit the processing duration of one pipeline stage (Requirement 22.3).

    Convenience wrapper over :func:`emit_metric` that fixes the metric name to
    :data:`METRIC_STAGE_DURATION_MS`, the unit to ``"Milliseconds"``, and adds
    the ``stage`` dimension so each of Extraction, Categorization, Aggregation,
    and Sheet generation is a distinct time series.
    """
    return emit_metric(
        METRIC_STAGE_DURATION_MS,
        duration_ms,
        unit="Milliseconds",
        dimensions={"stage": stage},
        stream=stream,
    )


# ---------------------------------------------------------------------------
# Internal
# ---------------------------------------------------------------------------


def _write_json_line(payload: Mapping[str, Any], stream: TextIO | None) -> None:
    """Write ``payload`` as one compact JSON line to ``stream`` (or stdout).

    ``default=str`` keeps the writer total: a value that is not natively
    JSON-serializable is stringified rather than raising, so logging can never
    itself crash a handler.
    """
    target = stream if stream is not None else sys.stdout
    target.write(json.dumps(payload, default=str, separators=(",", ":")) + "\n")
