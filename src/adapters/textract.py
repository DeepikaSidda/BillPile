"""Amazon Textract adapter: the single paid ``AnalyzeExpense`` call.

This is the adapter layer, so ``boto3``/``botocore`` are permitted here — they
must never appear under ``src/core/`` (design.md, "Module boundaries";
enforced by ``tests/test_import_boundary.py``). The module does exactly one
thing: hand a bucket/key pair to Textract expense analysis and return the raw
response dictionary. **No interpretation happens here.** All mapping of the
payload to Extracted_Fields lives in the pure :mod:`core.extract_map`, which is
unit-testable from recorded fixtures with no AWS access.

Error classification (Requirement 19.1/19.2)
--------------------------------------------
SQS drives retries with ``maxReceiveCount = 3`` and exponential backoff, so the
contract for this adapter is simple:

* **Retryable** failures — ``ThrottlingException``,
  ``ProvisionedThroughputExceededException``, ``InternalServerError`` and any
  5xx, plus connection/read timeouts — are allowed to **propagate**. The
  handler lets the message return to the queue and the step is retried until the
  Retry_Limit, at which point SQS redrives it to the DLQ (19.1, 19.2).
* **Non-retryable** failures — ``UnsupportedDocumentException``,
  ``InvalidParameterException``, ``DocumentTooLargeException`` — describe the
  document itself and will never succeed on retry. These are converted to a
  :class:`TerminalExtractionError` carrying a clear ``reason`` string so the
  handler can move the Bill_Record straight to ``failed`` without burning
  retries.

Exactly one ``AnalyzeExpense`` call is made per invocation (Requirement 3.1, and
the cost-guardrail spirit of 21.3): there is no client-side loop or fallback
that could issue a second paid request.

Validates: Requirements 3.1, 19.1, 19.2, 21.3.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

import boto3
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from botocore.exceptions import (
    ConnectionError as BotoConnectionError,
)

#: A recorded Textract ``AnalyzeExpense`` response — a plain JSON structure.
#: Re-exported from :mod:`core.extract_map` so the adapter and the pure mapper
#: agree on one type and callers/fixtures need not import any AWS type.
from core.extract_map import TextractExpenseDoc

# ---------------------------------------------------------------------------
# Error classification tables
# ---------------------------------------------------------------------------

#: Textract error codes that describe the *document* and will never succeed on
#: retry. Each maps to the ``reason`` string recorded on the Bill_Record when
#: the step is failed permanently (19.2).
NON_RETRYABLE_REASONS: Mapping[str, str] = {
    "UnsupportedDocumentException": "unsupported_document",
    "InvalidParameterException": "invalid_parameter",
    "DocumentTooLargeException": "document_too_large",
    "BadDocumentException": "bad_document",
    "InvalidS3ObjectException": "invalid_s3_object",
}

#: Textract error codes that are transient and should be retried by letting the
#: exception propagate back to the SQS consumer (19.1).
RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "ThrottlingException",
        "ThrottledException",
        "ProvisionedThroughputExceededException",
        "InternalServerError",
        "ServiceUnavailableException",
        "RequestTimeout",
        "RequestTimeoutException",
    }
)


# ---------------------------------------------------------------------------
# Terminal (non-retryable) failure signal
# ---------------------------------------------------------------------------


class TerminalExtractionError(Exception):
    """A non-retryable extraction failure.

    Raised for document-level Textract errors that will never succeed on retry
    (``UnsupportedDocumentException``, ``InvalidParameterException``,
    ``DocumentTooLargeException``). The handler catches this to move the
    Bill_Record straight to ``failed`` with ``reason``, skipping the retry
    budget entirely (19.2). ``code`` carries the original Textract error code
    for logging/audit.
    """

    def __init__(self, reason: str, *, code: str | None = None) -> None:
        self.reason = reason
        self.code = code
        super().__init__(reason if code is None else f"{reason} ({code})")


# ---------------------------------------------------------------------------
# Lazily-created module-level client
# ---------------------------------------------------------------------------

_CLIENT: Any | None = None


def _default_client() -> Any:
    """Return a process-wide Textract client, creating it on first use.

    The client is cached so a warm Lambda reuses one connection pool across
    invocations. Region is taken from the ``AWS_REGION`` environment variable
    (falling back to ``AWS_DEFAULT_REGION``); when neither is set, boto3's own
    configuration resolution applies.
    """
    global _CLIENT
    if _CLIENT is None:
        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        _CLIENT = boto3.client("textract", region_name=region)
    return _CLIENT


# ---------------------------------------------------------------------------
# The one API call
# ---------------------------------------------------------------------------


def _classify_and_raise(exc: ClientError) -> None:
    """Inspect a botocore ``ClientError`` and re-raise it under the right class.

    * Known non-retryable document errors → :class:`TerminalExtractionError`.
    * Known transient errors and any HTTP 5xx → re-raise the original error so
      SQS retries (19.1).
    * Any other 4xx client error → treated as terminal (a permanent client-side
      problem that a retry cannot fix), with a generic reason.
    * Anything else → re-raise so the failure is retried rather than silently
      swallowed.
    """
    error = exc.response.get("Error", {}) if isinstance(exc.response, Mapping) else {}
    code = error.get("Code", "")
    metadata = exc.response.get("ResponseMetadata", {}) if isinstance(exc.response, Mapping) else {}
    status = metadata.get("HTTPStatusCode")

    if code in NON_RETRYABLE_REASONS:
        raise TerminalExtractionError(NON_RETRYABLE_REASONS[code], code=code) from exc

    if code in RETRYABLE_ERROR_CODES:
        raise

    if isinstance(status, int) and status >= 500:
        # Server-side failure: transient, let SQS retry.
        raise

    if isinstance(status, int) and 400 <= status < 500:
        # An unrecognized client error that a retry will not fix.
        raise TerminalExtractionError("extraction_client_error", code=code) from exc

    # Unknown shape: prefer retry over silently dropping the bill.
    raise


def analyze_expense(
    bucket: str,
    key: str,
    *,
    client: Any | None = None,
) -> TextractExpenseDoc:
    """Run Amazon Textract ``AnalyzeExpense`` on one S3 object and return the raw response.

    Makes **exactly one** ``AnalyzeExpense`` API call against the object at
    ``s3://{bucket}/{key}`` and returns botocore's response ``dict`` verbatim
    (Requirement 3.1). No field aliasing, money parsing, or document-type
    classification happens here — that is the job of the pure
    :func:`core.extract_map.map_expense_document`.

    :param bucket: S3 bucket holding the uploaded object.
    :param key: S3 object key (``uploads/{user_id}/{upload_id}{ext}``).
    :param client: Optional injected Textract client, for testability. When
        omitted, a lazily-created module-level client is used.
    :returns: The raw ``AnalyzeExpense`` response mapping.
    :raises TerminalExtractionError: for non-retryable, document-level failures
        (19.2). The ``reason`` names the cause (``unsupported_document``,
        ``invalid_parameter``, ``document_too_large``, ...).
    :raises botocore.exceptions.ClientError: re-raised unchanged for transient
        failures (throttling, 5xx) so the SQS consumer retries (19.1).
    :raises botocore.exceptions.BotoCoreError: connection and read timeouts
        propagate for the same reason.
    """
    txt = client if client is not None else _default_client()

    try:
        response: TextractExpenseDoc = txt.analyze_expense(
            Document={"S3Object": {"Bucket": bucket, "Name": key}}
        )
    except (
        ConnectTimeoutError,
        ReadTimeoutError,
        EndpointConnectionError,
        BotoConnectionError,
    ):
        # Network-level timeouts/connectivity: transient, let SQS retry (19.1).
        raise
    except ClientError as exc:
        _classify_and_raise(exc)
        raise  # pragma: no cover - _classify_and_raise always raises

    return response
