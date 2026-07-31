"""Categorization_Service core: build the prompt and parse the model reply.

Two pure functions plus one result type back the Categorization_Service
(Requirement 4). :func:`build_category_prompt` renders the strict Bedrock
contract from design.md ("Categorization contract"); :func:`parse_category_response`
is the *only* place a model reply is trusted, and it trusts nothing — every
possible byte sequence the model can return, including empty and adversarial
ones, is clamped to a member of the Category_Domain (Property 16, Requirement
4.2).

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore``. It depends only on the standard library (``json``, ``re``) and the
domain models. The actual Bedrock call lives in the adapter layer.

Validates: Requirements 4.1 (assign exactly one Category from the
Category_Domain), 4.2 (out-of-domain → ``Other`` at confidence 0.0), 4.3 (store
the reported Category Confidence_Score).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Sequence

from core.models import CATEGORY_DOMAIN, DEFAULT_CATEGORY, Category, ExtractedFields

#: The Category_Domain rendered in a fixed, human-readable order for the prompt.
#: ``CATEGORY_DOMAIN`` is a ``frozenset`` (unordered); this tuple pins the exact
#: enumeration shown to the model so the prompt is reproducible. It is validated
#: against ``CATEGORY_DOMAIN`` at import time so the two can never drift apart.
_CATEGORY_ORDER: tuple[Category, ...] = (
    "Rent",
    "Electricity",
    "Water",
    "Gas",
    "Internet",
    "Mobile",
    "Insurance",
    "Subscriptions",
    "Groceries",
    "Dining",
    "Travel",
    "Fuel",
    "Healthcare",
    "Education",
    "Other",
)

assert set(_CATEGORY_ORDER) == set(CATEGORY_DOMAIN), (
    "_CATEGORY_ORDER must enumerate exactly the Category_Domain"
)

#: Fallback reason codes recorded on a :class:`CategoryVerdict` when the model
#: reply could not be used as-is (design.md "Categorization contract" steps 2-3).
_REASON_NOT_JSON = "not_json"
_REASON_OUT_OF_DOMAIN = "out_of_domain"
_REASON_MISSING_FIELD = "missing_field"

#: Matches a leading/trailing Markdown code fence, e.g. ```json … ``` .
_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\n?|```")


@dataclass(frozen=True)
class CategoryVerdict:
    """The outcome of parsing a categorization model reply (design.md).

    ``category`` is *always* a member of the Category_Domain — unusable replies
    collapse to :data:`~core.models.DEFAULT_CATEGORY` (Requirement 4.2).
    ``confidence`` is the reported Category Confidence_Score in ``[0.0, 1.0]``,
    or ``0.0`` when the reply was unusable (Requirement 4.3). ``fallback_reason``
    names why a fallback happened, or is ``None`` for a clean in-domain reply.
    """

    category: Category
    confidence: float
    fallback_reason: str | None


def _fallback(reason: str) -> CategoryVerdict:
    """Return the ``Other`` / 0.0 verdict carrying ``reason`` (Requirement 4.2)."""
    return CategoryVerdict(
        category=DEFAULT_CATEGORY, confidence=0.0, fallback_reason=reason
    )


def build_category_prompt(
    fields: ExtractedFields, line_item_names: Sequence[str]
) -> str:
    """Render the Bedrock categorization prompt for one Bill (design.md).

    Produces the strict contract from design.md: a system instruction to reply
    with JSON only, the exact enumeration of allowed categories, the Bill's
    context (biller, document type, amount, line items), and the required reply
    shape. The model is asked to return
    ``{"category": <one allowed category>, "confidence": <0.0-1.0>}`` and nothing
    else (Requirement 4.1).

    ``line_item_names`` is passed explicitly rather than read off ``fields`` so
    the caller controls truncation and ordering. Missing context values render
    as ``unknown`` so the prompt stays well-formed for any input.
    """
    allowed = ", ".join(_CATEGORY_ORDER)

    biller = fields.biller_name or "unknown"
    document_type = getattr(fields.document_type, "value", fields.document_type)

    amount_minor = fields.amount_minor
    if amount_minor is None:
        amount = "unknown"
    else:
        currency = fields.currency or ""
        amount = f"{amount_minor} {currency}".strip()

    items = ", ".join(name for name in line_item_names if name) or "none"

    return (
        "System: You classify household bills into exactly one category.\n"
        "        Reply with JSON only, no prose, no code fence.\n"
        f"User:   Allowed categories: {allowed}.\n"
        "        Bill:\n"
        f"          biller: {biller}\n"
        f"          document_type: {document_type}\n"
        f"          amount: {amount}\n"
        f"          line_items: {items}\n"
        '        Reply exactly: {"category": "<one allowed category>", '
        '"confidence": <0.0-1.0>}'
    )


def _first_balanced_object(text: str) -> str | None:
    """Return the first balanced ``{…}`` span in ``text``, or ``None``.

    Scans for the first ``{`` and walks forward tracking brace depth, honouring
    JSON string literals (and escapes) so braces inside strings do not skew the
    balance. Returns the substring from that ``{`` to its matching ``}``.
    """
    start = text.find("{")
    if start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def parse_category_response(raw: str) -> CategoryVerdict:
    """Parse a categorization model reply into a trusted :class:`CategoryVerdict`.

    The single place a model reply is trusted, and it trusts nothing (design.md
    "Categorization contract"):

    1. Strip any Markdown code fence, take the first balanced ``{…}`` span, and
       ``json.loads`` it. If there is no object span or it is not valid JSON,
       fall back to ``Other`` at confidence ``0.0`` with reason ``not_json``.
    2. If the ``category`` key is absent, fall back to ``Other`` / ``0.0`` with
       reason ``missing_field``.
    3. If ``category`` is not an exact member of the Category_Domain after
       trimming, fall back to ``Other`` / ``0.0`` with reason ``out_of_domain``
       (Requirement 4.2).
    4. Otherwise return the in-domain category with its reported confidence
       (Requirement 4.3), clamping a missing or out-of-``[0.0, 1.0]`` confidence
       to ``0.0``. A clean in-domain reply carries ``fallback_reason = None``.

    Total over every possible ``raw`` string, so the resulting ``category`` is
    always a member of the Category_Domain (Property 16).
    """
    if not isinstance(raw, str):
        return _fallback(_REASON_NOT_JSON)

    stripped = _FENCE_RE.sub("", raw)
    span = _first_balanced_object(stripped)
    if span is None:
        return _fallback(_REASON_NOT_JSON)

    try:
        parsed = json.loads(span)
    except (ValueError, TypeError):
        return _fallback(_REASON_NOT_JSON)

    if not isinstance(parsed, dict) or "category" not in parsed:
        return _fallback(_REASON_MISSING_FIELD)

    label = parsed["category"]
    if not isinstance(label, str):
        return _fallback(_REASON_OUT_OF_DOMAIN)

    category = label.strip()
    if category not in CATEGORY_DOMAIN:
        return _fallback(_REASON_OUT_OF_DOMAIN)

    confidence = _clamp_confidence(parsed.get("confidence"))
    return CategoryVerdict(
        category=category, confidence=confidence, fallback_reason=None
    )


def _clamp_confidence(value: object) -> float:
    """Coerce a reported confidence into ``[0.0, 1.0]``, else ``0.0``.

    A missing, non-numeric, boolean, or out-of-range confidence clamps to
    ``0.0`` (design.md "Categorization contract" step 4). ``bool`` is rejected
    explicitly because it is a subclass of ``int`` and a stray ``true`` should
    not read as ``1.0``.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    numeric = float(value)
    if numeric != numeric:  # NaN
        return 0.0
    if 0.0 <= numeric <= 1.0:
        return numeric
    return 0.0
