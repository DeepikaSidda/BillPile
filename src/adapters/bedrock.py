"""Amazon Bedrock adapter — a thin wrapper over ``bedrock-runtime`` InvokeModel.

The one model used across the system is ``amazon.nova-lite-v1:0`` (see design
"Bedrock Usage"). Two callers exist — categorization and the monthly summary —
and both run at ``temperature = 0`` for reproducible output.

This module is imperative and intentionally dumb: it builds the Amazon Nova
request body, calls the model exactly once, and returns the generated text
string. It performs no interpretation of that text — parsing and clamping live
in ``core.categorize`` / ``core.summary``.

Error handling mirrors the Textract adapter's retryable / non-retryable split:

* **Retryable** faults (``ThrottlingException``, ``ModelTimeoutException``,
  ``InternalServerError``, ``ServiceUnavailableException``, and any 5xx) are
  re-raised unchanged so the SQS redrive machinery retries the message with
  exponential backoff (Requirement 19.1).
* **Non-retryable** faults (``ValidationException``, ``AccessDeniedException``,
  ``ResourceNotFoundException``) are turned into a :class:`TerminalBedrockError`
  carrying a clear, stable reason code so the handler can move the record to
  ``failed`` without wasting the remaining attempts.

The raw model response is **never** logged (Requirement 20.7).
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import boto3
from botocore.exceptions import ClientError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from botocore.client import BaseClient

# Model and region come from the environment with safe defaults so the same
# code runs locally and in Lambda without edits.
DEFAULT_MODEL_ID = "amazon.nova-lite-v1:0"
DEFAULT_TEMPERATURE = 0.0

# Fault classification. These are the ``Error.Code`` values botocore surfaces
# on a ``ClientError`` for the bedrock-runtime service.
RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "ThrottlingException",
        "ModelTimeoutException",
        "InternalServerError",
        "ServiceUnavailableException",
        "ServiceUnavailable",
    }
)
NON_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "ValidationException",
        "AccessDeniedException",
        "ResourceNotFoundException",
    }
)


class TerminalBedrockError(Exception):
    """A non-retryable Bedrock failure. Retrying will not help.

    ``reason`` is a short, stable code (e.g. ``"validation_error"``) suitable
    for storing on the Bill_Record and in the Audit_Log.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason
        self.message = message


def _model_id() -> str:
    return os.environ.get("BEDROCK_MODEL_ID", DEFAULT_MODEL_ID)


def _region() -> str | None:
    # Prefer an explicit override, then the standard AWS env vars. When all are
    # unset boto3 resolves the region from the usual chain (config/instance).
    return (
        os.environ.get("BEDROCK_REGION")
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
    )


# Lazily-created module-level client so import stays cheap and unit tests can
# inject a fake client via ``BedrockClient`` without touching AWS.
_CLIENT: "BaseClient | None" = None


def _default_client() -> "BaseClient":
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = boto3.client("bedrock-runtime", region_name=_region())
    return _CLIENT


def _reason_for_code(code: str) -> str:
    return {
        "ValidationException": "validation_error",
        "AccessDeniedException": "access_denied",
        "ResourceNotFoundException": "model_not_found",
    }.get(code, "bedrock_terminal_error")


class BedrockClient:
    """InvokeModel wrapper bound to one bedrock-runtime client and model id.

    Pass an explicit ``client`` in tests (e.g. a stubbed botocore client). In
    production, construct with no arguments to use the lazily-created default
    client and the ``BEDROCK_MODEL_ID`` environment variable.
    """

    def __init__(self, client: "BaseClient | None" = None, model_id: str | None = None) -> None:
        self._client = client
        self._model_id = model_id or _model_id()

    @property
    def client(self) -> "BaseClient":
        if self._client is None:
            self._client = _default_client()
        return self._client

    def invoke_model(
        self,
        prompt: str,
        max_tokens: int,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> str:
        """Invoke Nova Lite once and return the generated text.

        Raises :class:`TerminalBedrockError` on non-retryable faults; re-raises
        retryable faults unchanged for the SQS redrive to handle.
        """
        body = _build_nova_request(prompt, max_tokens, temperature)
        try:
            response = self.client.invoke_model(
                modelId=self._model_id,
                contentType="application/json",
                accept="application/json",
                body=json.dumps(body),
            )
        except ClientError as exc:
            _handle_client_error(exc)
            raise  # unreachable; _handle_client_error always raises
        # NOTE: the raw model response is never logged (Requirement 20.7).
        return _extract_nova_text(response)


def invoke_model(
    prompt: str,
    max_tokens: int,
    temperature: float = DEFAULT_TEMPERATURE,
) -> str:
    """Module-level convenience over the default client (see :class:`BedrockClient`)."""
    return BedrockClient().invoke_model(prompt, max_tokens, temperature)


def _build_nova_request(prompt: str, max_tokens: int, temperature: float) -> dict:
    """Build the Amazon Nova InvokeModel request body.

    Nova takes a ``messages`` array whose content items are ``{"text": ...}``
    blocks, plus an ``inferenceConfig`` for the decoding parameters.
    """
    return {
        "messages": [
            {
                "role": "user",
                "content": [{"text": prompt}],
            }
        ],
        "inferenceConfig": {
            "maxTokens": max_tokens,
            "temperature": temperature,
        },
    }


def _extract_nova_text(response: dict) -> str:
    """Pull the generated text out of a Nova InvokeModel response.

    Shape: ``{"output": {"message": {"content": [{"text": "..."}]}}, ...}``.
    Concatenates every text block so a multi-block reply is not truncated.
    """
    raw = response["body"].read()
    payload = json.loads(raw)
    content = payload.get("output", {}).get("message", {}).get("content", [])
    return "".join(block.get("text", "") for block in content)


def _handle_client_error(exc: ClientError) -> None:
    """Re-raise retryable faults; convert non-retryable faults to terminal.

    Never returns — always raises.
    """
    code = exc.response.get("Error", {}).get("Code", "")
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")

    if code in NON_RETRYABLE_ERROR_CODES:
        message = exc.response.get("Error", {}).get("Message", str(exc))
        raise TerminalBedrockError(_reason_for_code(code), message) from exc

    # Retryable: named codes, or any server-side (5xx) fault.
    if code in RETRYABLE_ERROR_CODES or (isinstance(status, int) and status >= 500):
        raise exc

    # Unknown client-side fault: treat as terminal so we don't burn retries on
    # something that will never succeed.
    message = exc.response.get("Error", {}).get("Message", str(exc))
    raise TerminalBedrockError("bedrock_terminal_error", message) from exc
