"""ISO 4217 minor-unit money handling for the receipt-to-spreadsheet feature.

One rule, applied everywhere: **money is a signed integer count of minor units,
plus an ISO 4217 currency code.** No ``float`` appears anywhere in this module.
``Decimal`` is used only to parse a decimal string from Textract into minor
units. See design.md, "Data Models -> Money".

This module is part of ``src/core`` and MUST NOT import ``boto3`` or
``botocore`` — it depends only on the standard library.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Mapping

# Currencies whose minor-unit exponent differs from the ``DEFAULT_EXPONENT`` of 2.
# Zero-decimal currencies (the amount is already in the smallest unit) and
# three-decimal currencies. Every other ISO 4217 currency uses two decimals.
MINOR_UNIT_EXPONENT: Mapping[str, int] = {
    # Zero-decimal currencies.
    "JPY": 0,
    "KRW": 0,
    "VND": 0,
    "CLP": 0,
    "ISK": 0,
    "PYG": 0,
    "RWF": 0,
    "UGX": 0,
    "VUV": 0,
    "XAF": 0,
    "XOF": 0,
    "XPF": 0,
    "KMF": 0,
    "DJF": 0,
    "GNF": 0,
    # Three-decimal currencies.
    "BHD": 3,
    "IQD": 3,
    "JOD": 3,
    "KWD": 3,
    "LYD": 3,
    "OMR": 3,
    "TND": 3,
}

DEFAULT_EXPONENT = 2

# Any character that is not a digit, a separator, or a sign is discarded before
# parsing (currency symbols, whitespace, letters, and so on).
_NON_NUMERIC = re.compile(r"[^0-9.,\-]")
_TEN = Decimal(10)


def exponent(currency: str) -> int:
    """Return the ISO 4217 minor-unit exponent for ``currency``.

    Falls back to ``DEFAULT_EXPONENT`` (2) for any currency not in the table.
    The lookup is case-insensitive.
    """
    return MINOR_UNIT_EXPONENT.get(currency.strip().upper(), DEFAULT_EXPONENT)


def format_minor(amount_minor: int, currency: str) -> str:
    """Render ``amount_minor`` as a fixed-point decimal string for ``currency``.

    The number of fractional digits is the currency's minor-unit exponent, so
    ``format_minor(123456, "INR") == "1234.56"``, ``format_minor(1000, "JPY")``
    is ``"1000"`` (zero decimals), and ``format_minor(1234567, "KWD")`` is
    ``"1234.567"`` (three decimals). Negative amounts keep a leading ``-``.

    Uses only integer arithmetic — no ``float`` — so the output is exact.
    """
    exp = exponent(currency)
    sign = "-" if amount_minor < 0 else ""
    digits = str(abs(amount_minor))
    if exp == 0:
        return f"{sign}{digits}"
    # Left-pad so there is at least one integer digit before the decimal point.
    digits = digits.zfill(exp + 1)
    int_part = digits[:-exp]
    frac_part = digits[-exp:]
    return f"{sign}{int_part}.{frac_part}"


def parse_to_minor(text: str, currency: str) -> int:
    """Parse a monetary ``text`` value into integer minor units for ``currency``.

    Parsing goes through ``Decimal`` — never ``float`` — and tolerates currency
    symbols, surrounding whitespace, thousands separators, and accounting-style
    parentheses for negatives. For example ``parse_to_minor("1,234.56", "INR")``
    is ``123456`` and ``parse_to_minor("$1,000", "JPY")`` is ``1000``.

    A value with more fractional precision than the currency supports is rounded
    half-up to the currency's exponent.
    """
    exp = exponent(currency)

    s = text.strip()
    negative = False
    # Accounting notation: "(1,234.56)" means a negative amount.
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1]

    cleaned = _NON_NUMERIC.sub("", s)
    if cleaned.startswith("-"):
        negative = True
    cleaned = cleaned.replace("-", "")

    cleaned = _normalize_separators(cleaned)

    if cleaned in ("", ".", ","):
        d = Decimal(0)
    else:
        d = Decimal(cleaned)

    if negative:
        d = -abs(d)

    scaled = (d * (_TEN**exp)).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(scaled)


def _normalize_separators(cleaned: str) -> str:
    """Collapse thousands separators and pin the decimal point to ``.``.

    Handles the common ``1,234.56`` (comma thousands, dot decimal) form as well
    as a lone comma acting as either a decimal point (``12,50``) or a thousands
    separator (``1,234``), and repeated separators used for grouping.
    """
    has_dot = "." in cleaned
    has_comma = "," in cleaned

    if has_dot and has_comma:
        # The right-most separator is the decimal point; the other groups.
        if cleaned.rfind(".") > cleaned.rfind(","):
            decimal_sep, thousands_sep = ".", ","
        else:
            decimal_sep, thousands_sep = ",", "."
        cleaned = cleaned.replace(thousands_sep, "")
        return cleaned.replace(decimal_sep, ".")

    if has_comma:
        parts = cleaned.split(",")
        # A single comma with other than three trailing digits reads as a
        # decimal point; anything else is thousands grouping.
        if len(parts) == 2 and len(parts[1]) != 3:
            return parts[0] + "." + parts[1]
        return cleaned.replace(",", "")

    if has_dot:
        parts = cleaned.split(".")
        # Repeated dots are thousands grouping (e.g. "1.234.567").
        if len(parts) > 2:
            return cleaned.replace(".", "")

    return cleaned
