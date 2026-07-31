"""Amazon SES adapter: send the Monthly_Close_Out email (Notification_Service).

This is the adapter layer, so ``boto3``/``botocore`` are permitted here — they
must never appear under ``src/core/`` (design.md, "Module boundaries"; enforced
by ``tests/test_import_boundary.py``). The module does exactly one thing: hand a
rendered :class:`~core.closeout.EmailMessage` to Amazon SES ``send_email`` and
return the SES ``MessageId``. No decision about *what* the email says lives here —
that all belongs to the pure :func:`core.closeout.build_closeout`.

The from-address is taken from the ``SES_FROM_ADDRESS`` environment variable
(overridable per call for tests). In a sandboxed SES account both the sender and
the recipient must be verified identities, which is fine for a household
deployment (design.md, "Notification_Service").

Error classification (mirrors :mod:`adapters.textract`)
-------------------------------------------------------
* **Retryable** failures — ``Throttling``, ``TooManyRequestsException``,
  ``ServiceUnavailable``, and any HTTP 5xx, plus connection/read timeouts — are
  allowed to **propagate** so the caller (or the schedule's next hourly fire)
  retries. The ``CLOSEOUT#{month}`` marker is only claimed once, so a retry after
  a transient send failure is bounded by that marker.
* **Non-retryable** failures — ``MessageRejected``,
  ``MailFromDomainNotVerifiedException``, ``ConfigurationSetDoesNotExistException``,
  and unrecognized 4xx client errors — describe the request or identity and will
  never succeed on retry. These are converted to a :class:`TerminalEmailError`
  carrying a clear ``reason`` so the caller can record the failure and move on
  without re-sending.

Validates: Requirements 18.1, 18.2, 18.3 (delivery of the Monthly_Close_Out).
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

from core.closeout import EmailMessage

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

#: Environment variable holding the verified SES sender address. A ``from_address``
#: argument overrides it (used by tests); when neither is set, :func:`send_email`
#: raises :class:`ValueError` rather than sending from an unknown identity.
FROM_ADDRESS_ENV: str = "SES_FROM_ADDRESS"

#: Character set declared on the email subject and body.
_CHARSET: str = "UTF-8"


# ---------------------------------------------------------------------------
# Error classification tables
# ---------------------------------------------------------------------------

#: SES error codes that describe the request/identity and will never succeed on
#: retry. Each maps to the ``reason`` string carried on :class:`TerminalEmailError`.
NON_RETRYABLE_REASONS: Mapping[str, str] = {
    "MessageRejected": "message_rejected",
    "MailFromDomainNotVerifiedException": "mail_from_not_verified",
    "ConfigurationSetDoesNotExistException": "configuration_set_missing",
    "ConfigurationSetSendingPausedException": "configuration_set_paused",
    "AccountSendingPausedException": "account_sending_paused",
}

#: SES error codes that are transient and should be retried by letting the
#: exception propagate to the caller.
RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "TooManyRequestsException",
        "ServiceUnavailable",
        "InternalServerError",
        "InternalFailure",
    }
)


# ---------------------------------------------------------------------------
# Terminal (non-retryable) failure signal
# ---------------------------------------------------------------------------


class TerminalEmailError(Exception):
    """A non-retryable email-send failure.

    Raised for request- or identity-level SES errors that a retry cannot fix
    (``MessageRejected``, ``MailFromDomainNotVerifiedException``, ...). The
    caller catches this to record the failure for that User and continue with the
    others, rather than burning retries on a send that can never succeed.
    ``code`` carries the original SES error code for logging/audit.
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
    """Return a process-wide SES client, creating it on first use.

    The client is cached so a warm Lambda reuses one connection pool across
    invocations. Region is taken from ``AWS_REGION`` (falling back to
    ``AWS_DEFAULT_REGION``); when neither is set, boto3's own configuration
    resolution applies.
    """
    global _CLIENT
    if _CLIENT is None:
        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        _CLIENT = boto3.client("ses", region_name=region)
    return _CLIENT


# ---------------------------------------------------------------------------
# The one API call
# ---------------------------------------------------------------------------


def _classify_and_raise(exc: ClientError) -> None:
    """Inspect a botocore ``ClientError`` and re-raise it under the right class.

    * Known non-retryable request/identity errors → :class:`TerminalEmailError`.
    * Known transient errors and any HTTP 5xx → re-raise the original error so
      the caller retries.
    * Any other 4xx client error → treated as terminal (a permanent client-side
      problem a retry cannot fix), with a generic reason.
    * Anything else → re-raise so the failure is retried rather than swallowed.
    """
    error = exc.response.get("Error", {}) if isinstance(exc.response, Mapping) else {}
    code = error.get("Code", "")
    metadata = (
        exc.response.get("ResponseMetadata", {})
        if isinstance(exc.response, Mapping)
        else {}
    )
    status = metadata.get("HTTPStatusCode")

    if code in NON_RETRYABLE_REASONS:
        raise TerminalEmailError(NON_RETRYABLE_REASONS[code], code=code) from exc

    if code in RETRYABLE_ERROR_CODES:
        raise

    if isinstance(status, int) and status >= 500:
        # Server-side failure: transient, let the caller retry.
        raise

    if isinstance(status, int) and 400 <= status < 500:
        # An unrecognized client error that a retry will not fix.
        raise TerminalEmailError("email_client_error", code=code) from exc

    # Unknown shape: prefer retry over silently dropping the email.
    raise


def send_email(
    message: EmailMessage,
    *,
    client: Any | None = None,
    from_address: str | None = None,
) -> str:
    """Send one Monthly_Close_Out email through Amazon SES and return the MessageId.

    Makes **exactly one** SES ``send_email`` call to ``message.recipient`` with
    ``message.subject`` and ``message.body_text``. The sender is
    ``from_address`` when supplied, else the ``SES_FROM_ADDRESS`` environment
    variable.

    :param message: The rendered :class:`~core.closeout.EmailMessage`.
    :param client: Optional injected SES client, for testability. When omitted a
        lazily-created module-level client is used.
    :param from_address: Optional sender override; defaults to the
        ``SES_FROM_ADDRESS`` environment variable.
    :returns: The SES ``MessageId`` of the accepted message.
    :raises ValueError: when ``message.recipient`` is ``None`` (the User has set
        no Notification_Email) or when no from-address is configured — in both
        cases nothing is sent.
    :raises TerminalEmailError: for non-retryable request/identity failures.
    :raises botocore.exceptions.ClientError: re-raised unchanged for transient
        failures (throttling, 5xx) so the caller retries.
    :raises botocore.exceptions.BotoCoreError: connection and read timeouts
        propagate for the same reason.
    """
    if message.recipient is None:
        raise ValueError(
            "cannot send Monthly_Close_Out: recipient is None "
            "(User has no Notification_Email)"
        )

    sender = from_address or os.environ.get(FROM_ADDRESS_ENV)
    if not sender:
        raise ValueError(
            f"no sender address: set the {FROM_ADDRESS_ENV} environment variable "
            "or pass from_address"
        )

    ses = client if client is not None else _default_client()

    try:
        response = ses.send_email(
            Source=sender,
            Destination={"ToAddresses": [message.recipient]},
            Message={
                "Subject": {"Data": message.subject, "Charset": _CHARSET},
                "Body": {
                    "Text": {"Data": message.body_text, "Charset": _CHARSET}
                },
            },
        )
    except (
        ConnectTimeoutError,
        ReadTimeoutError,
        EndpointConnectionError,
        BotoConnectionError,
    ):
        # Network-level timeouts/connectivity: transient, let the caller retry.
        raise
    except ClientError as exc:
        _classify_and_raise(exc)
        raise  # pragma: no cover - _classify_and_raise always raises

    return response.get("MessageId", "")
