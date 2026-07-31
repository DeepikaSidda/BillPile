"""DynamoDB single-table repository for the receipt-to-spreadsheet feature.

This is an ADAPTER: it is one of the few places below the handler layer where
``boto3`` is allowed (design.md, "Module boundaries" — AWS never appears under
``src/core/``, but adapters are thin, imperative, and moto-tested). It may import
``core.models`` because adapters are permitted to depend on core.

Everything the pipeline stores lives in one on-demand table, ``expenses``, keyed
by ``PK`` / ``SK`` with two sparse GSIs (design.md, "DynamoDB single-table
design"):

===============  ===========================  =====================================
Item             PK                           SK
===============  ===========================  =====================================
Bill_Record      ``USER#{user_id}``           ``BILL#{bill_id}``
Content_Hash      ``USER#{user_id}``           ``HASH#{sha256}``
Duplicate_Key     ``USER#{user_id}``           ``DUP#{dup_hash}``
User_Settings     ``USER#{user_id}``           ``SETTINGS``
Audit_Log entry   ``USER#{user_id}``           ``AUDIT#{bill_id}#{ts}#{seq}``
Upload quota      ``USER#{user_id}``           ``QUOTA#{YYYY-MM}``
Sheet publish     ``USER#{user_id}``           ``SHEET``
Close-out marker  ``USER#{user_id}``           ``CLOSEOUT#{YYYY-MM}``
===============  ===========================  =====================================

The two GSIs are sparse — ``GSI1PK/GSI1SK`` and ``GSI2PK/GSI2SK`` are written
**only on Bill_Records**, so claims, audit rows, settings, quota counters, and
markers never enter an index:

* ``GSI1`` (month index): ``GSI1PK = USER#{user_id}#MONTH#{YYYY-MM}``,
  ``GSI1SK = CAT#{category}#DT#{date}#BILL#{bill_id}`` — pre-sorted in the exact
  DETAIL row order of Requirement 8.4. Written when Status is neither ``failed``
  nor ``deleted``.
* ``GSI2`` (biller index): ``GSI2PK = USER#{user_id}#BILLER#{normalized_biller}``,
  ``GSI2SK = MONTH#{YYYY-MM}#BILL#{bill_id}`` — recurring-biller detection
  (11.1). Written on Included Bill_Records (``confirmed`` / ``needs_review``).

Validates: Requirements 2.1 (idempotent hash claim), 6.1 (duplicate-key claim),
7.8 (monotonic publish-slot guard), 11.1 (biller index for recurring detection),
14.7 (append-only Audit_Log), 15.1 (soft-delete persisted), 21.1 (300/month
quota counter), 22.1 (Audit_Log append is conditional so a replay cannot
double-append).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping

import boto3
from botocore.exceptions import ClientError

from core.models import (
    DEFAULT_INCREASE_THRESHOLD_PCT,
    DEFAULT_TIME_ZONE,
    BillRecord,
    DocumentType,
    ExtractedFields,
    LineItem,
    MonthRule,
    Status,
    UserSettings,
)
from core.status import AuditEntry

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

#: Environment variable holding the DynamoDB table name. A constructor argument
#: overrides it, which is what the moto-backed tests (task 9.5) use.
TABLE_NAME_ENV: str = "EXPENSES_TABLE"

#: Fallback table name when neither the constructor nor the env var supplies one.
DEFAULT_TABLE_NAME: str = "expenses"

#: GSI logical names, matching the SAM template (design.md, "DynamoDB").
GSI1_MONTH_INDEX: str = "GSI1"
GSI2_BILLER_INDEX: str = "GSI2"

#: The ``entity`` discriminator written on every item.
ENTITY_BILL: str = "BILL"
ENTITY_HASH: str = "HASH"
ENTITY_DUP: str = "DUP"
ENTITY_QUOTA: str = "QUOTA"
ENTITY_SHEET: str = "SHEET"
ENTITY_AUDIT: str = "AUDIT"
ENTITY_SETTINGS: str = "SETTINGS"
ENTITY_CLOSEOUT: str = "CLOSEOUT"

#: The sort key of the singleton User_Settings item for a User. The SK is the
#: literal string ``SETTINGS`` (design.md, "DynamoDB single-table design").
SETTINGS_SK: str = "SETTINGS"

#: Statuses that keep a Bill_Record out of the GSI1 month index (design.md).
_GSI1_EXCLUDED_STATUSES: frozenset[Status] = frozenset({Status.FAILED, Status.DELETED})

#: Statuses that place a Bill_Record in the GSI2 biller index — the Included set
#: used for recurring-biller detection (11.1).
_GSI2_INCLUDED_STATUSES: frozenset[Status] = frozenset(
    {Status.CONFIRMED, Status.NEEDS_REVIEW}
)

#: Correction keys whose stored values are calendar dates and must be reparsed
#: from their ISO string form when a Bill_Record is read back.
_DATE_CORRECTION_KEYS: frozenset[str] = frozenset(
    {"billing_period_start", "billing_period_end", "purchase_date", "due_date"}
)


# ---------------------------------------------------------------------------
# Key helpers
# ---------------------------------------------------------------------------


def user_pk(user_id: str) -> str:
    """The partition key for every item owned by ``user_id`` (20.3, 20.5)."""
    return f"USER#{user_id}"


def bill_sk(bill_id: str) -> str:
    return f"BILL#{bill_id}"


def hash_sk(content_hash: str) -> str:
    return f"HASH#{content_hash}"


def dup_sk(dup_hash: str) -> str:
    return f"DUP#{dup_hash}"


def quota_sk(month: str) -> str:
    return f"QUOTA#{month}"


def audit_sk(bill_id: str, at: str, seq: int) -> str:
    return f"AUDIT#{bill_id}#{at}#{seq:04d}"


def closeout_sk(month: str) -> str:
    """The sort key of the Monthly_Close_Out marker for one Expense_Month (18.1)."""
    return f"CLOSEOUT#{month}"


def _normalize_biller(name: str | None) -> str:
    """Trim, collapse internal whitespace, and casefold a biller name (6.3)."""
    if not name:
        return ""
    return " ".join(name.split()).casefold()


# ---------------------------------------------------------------------------
# Result value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClaimResult:
    """The outcome of a conditional claim (content hash or duplicate key).

    ``claimed`` is ``True`` when this call won the conditional PutItem and now
    owns the key; ``False`` on ``ConditionalCheckFailedException``, meaning an
    existing item already owns it. On a conflict ``existing`` carries the item
    that won, so the caller can link an object key (2.1) or record
    ``duplicate_of`` (6.1).
    """

    claimed: bool
    existing: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class QuotaResult:
    """The outcome of an atomic quota increment (21.1).

    ``allowed`` is ``True`` when the increment succeeded under the
    ``count < limit`` condition; ``count`` is the counter value after the
    attempt (the observed value on rejection).
    """

    allowed: bool
    count: int


# ---------------------------------------------------------------------------
# Value encoding / decoding
# ---------------------------------------------------------------------------


def _encode(value: Any) -> Any:
    """Recursively convert a Python value to a DynamoDB-resource-safe value.

    DynamoDB's resource interface rejects ``float`` and does not know about
    ``date``/``datetime``/``Enum``. We convert:

    * ``float`` -> ``Decimal`` via its ``str`` form (avoids binary-float noise);
    * ``datetime`` / ``date`` -> ISO 8601 string;
    * ``Enum`` -> its ``.value``;
    * ``tuple`` -> ``list``; nested lists and dicts recurse.

    ``bool`` is passed through untouched (it must not be coerced to ``Decimal``),
    and ``int`` is left as-is so Amount_Minor stays an exact integer.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    if isinstance(value, dict):
        return {k: _encode(v) for k, v in value.items()}
    return value


def _drop_none(item: dict[str, Any]) -> dict[str, Any]:
    """Return ``item`` without top-level keys whose value is ``None``.

    Keeps items compact and lets readers use ``dict.get`` with confidence that a
    present key holds a real value. Nested ``None`` (e.g. inside ``corrections``)
    is left intact.
    """
    return {k: v for k, v in item.items() if v is not None}


def _to_int(value: Any) -> int | None:
    """Coerce a stored numeric (``Decimal``) back to ``int``; ``None`` stays ``None``."""
    if value is None:
        return None
    return int(value)


def _to_float(value: Any) -> float | None:
    """Coerce a stored numeric (``Decimal``) back to ``float``; ``None`` stays ``None``."""
    if value is None:
        return None
    return float(value)


def _to_date(value: Any) -> date | None:
    """Parse an ISO date string back to ``date``; ``None`` stays ``None``."""
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value))


def _to_datetime(value: Any) -> datetime | None:
    """Parse an ISO datetime string back to ``datetime``; ``None`` stays ``None``."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value)
    # ``datetime.fromisoformat`` in 3.12 accepts a trailing ``Z``, but normalize
    # defensively for values produced by other writers.
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


# ---------------------------------------------------------------------------
# Bill_Record serialization
# ---------------------------------------------------------------------------


def _line_item_to_item(li: LineItem) -> dict[str, Any]:
    return _drop_none(
        {
            "description": li.description,
            "quantity": li.quantity,
            "unit_price_minor": li.unit_price_minor,
            "amount_minor": li.amount_minor,
            "currency": li.currency,
        }
    )


def _line_item_from_item(raw: Mapping[str, Any]) -> LineItem:
    return LineItem(
        description=raw.get("description", ""),
        quantity=_to_int(raw.get("quantity")),
        unit_price_minor=_to_int(raw.get("unit_price_minor")),
        amount_minor=_to_int(raw.get("amount_minor")),
        currency=raw.get("currency"),
    )


def bill_to_item(rec: BillRecord) -> dict[str, Any]:
    """Serialize a :class:`BillRecord` to its DynamoDB item dict.

    Writes the base attributes plus the sparse GSI keys. ``GSI1*`` is written
    only when the Status is neither ``failed`` nor ``deleted`` and an
    Expense_Month is assigned; ``GSI2*`` is written only for Included records
    (``confirmed`` / ``needs_review``) that carry a biller name — so both indexes
    stay sparse (design.md).
    """
    f = rec.fields
    biller_normalized = _normalize_biller(rec.biller_name)
    effective_date = rec.effective_date

    item: dict[str, Any] = {
        "PK": user_pk(rec.user_id),
        "SK": bill_sk(rec.bill_id),
        "entity": ENTITY_BILL,
        "bill_id": rec.bill_id,
        "user_id": rec.user_id,
        "status": rec.status,
        "status_reason": rec.reason,
        "object_keys": list(rec.object_keys),
        "content_hash": rec.content_hash,
        "uploaded_at": rec.uploaded_at,
        # Extracted / effective fields.
        "document_type": f.document_type,
        "biller_name": f.biller_name,
        "biller_normalized": biller_normalized or None,
        "bill_number": f.bill_number,
        "billing_period_start": f.billing_period_start,
        "billing_period_end": f.billing_period_end,
        "due_date": f.due_date,
        "purchase_date": f.purchase_date,
        "amount_due": f.amount_due,
        "total_amount": f.total_amount,
        "currency": f.currency,
        "paid_flag": f.paid_flag,
        "line_items": [_line_item_to_item(li) for li in f.line_items],
        # Categorization / month / confidence.
        "category": rec.category,
        "category_confidence": rec.category_confidence,
        "expense_month": rec.expense_month,
        "month_rule": rec.month_rule,
        "confidences": dict(rec.field_confidences),
        "low_confidence_fields": list(rec.low_confidence_fields),
        "corrections": dict(rec.corrections),
        "anomaly_flags": list(rec.anomaly_flags),
        "duplicate_of": rec.duplicate_of,
        "attempts": rec.attempts,
        "late_arrival": rec.late_arrival,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
    }

    # Sparse GSI1 (month index): non-failed, non-deleted, with a month assigned.
    if rec.status not in _GSI1_EXCLUDED_STATUSES and rec.expense_month:
        date_part = effective_date.isoformat() if effective_date else ""
        item["GSI1PK"] = f"{user_pk(rec.user_id)}#MONTH#{rec.expense_month}"
        item["GSI1SK"] = f"CAT#{rec.effective_category}#DT#{date_part}#BILL#{rec.bill_id}"

    # Sparse GSI2 (biller index): Included records with a biller name.
    if (
        rec.status in _GSI2_INCLUDED_STATUSES
        and biller_normalized
        and rec.expense_month
    ):
        item["GSI2PK"] = f"{user_pk(rec.user_id)}#BILLER#{biller_normalized}"
        item["GSI2SK"] = f"MONTH#{rec.expense_month}#BILL#{rec.bill_id}"

    return _encode(_drop_none(item))


def _corrections_from_item(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Reconstruct the ``corrections`` mapping, reparsing date-valued fields."""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _DATE_CORRECTION_KEYS:
            out[key] = _to_date(value)
        elif key == "amount":
            out[key] = _to_int(value)
        else:
            out[key] = value
    return out


def item_to_bill(item: Mapping[str, Any]) -> BillRecord:
    """Deserialize a DynamoDB item dict back into a :class:`BillRecord`.

    The inverse of :func:`bill_to_item` over the Bill_Record attributes; GSI key
    attributes are derived on write and ignored on read.
    """
    line_items = tuple(
        _line_item_from_item(li) for li in item.get("line_items", []) or []
    )
    fields = ExtractedFields(
        document_type=DocumentType(item["document_type"]),
        biller_name=item.get("biller_name"),
        bill_number=item.get("bill_number"),
        billing_period_start=_to_date(item.get("billing_period_start")),
        billing_period_end=_to_date(item.get("billing_period_end")),
        due_date=_to_date(item.get("due_date")),
        purchase_date=_to_date(item.get("purchase_date")),
        amount_due=_to_int(item.get("amount_due")),
        total_amount=_to_int(item.get("total_amount")),
        currency=item.get("currency"),
        paid_flag=item.get("paid_flag"),
        line_items=line_items,
    )

    confidences = {
        k: _to_float(v) for k, v in (item.get("confidences") or {}).items()
    }

    month_rule_raw = item.get("month_rule")

    return BillRecord(
        bill_id=item["bill_id"],
        user_id=item["user_id"],
        status=Status(item["status"]),
        fields=fields,
        uploaded_at=_to_datetime(item.get("uploaded_at")),
        content_hash=item.get("content_hash"),
        object_keys=tuple(item.get("object_keys", []) or []),
        category=item.get("category"),
        category_confidence=_to_float(item.get("category_confidence")) or 0.0,
        expense_month=item.get("expense_month"),
        month_rule=MonthRule(month_rule_raw) if month_rule_raw else None,
        field_confidences=confidences,
        low_confidence_fields=tuple(item.get("low_confidence_fields", []) or []),
        corrections=_corrections_from_item(item.get("corrections") or {}),
        anomaly_flags=tuple(item.get("anomaly_flags", []) or []),
        duplicate_of=item.get("duplicate_of"),
        reason=item.get("status_reason"),
        attempts=_to_int(item.get("attempts")) or 0,
        late_arrival=bool(item.get("late_arrival", False)),
        created_at=_to_datetime(item.get("created_at")),
        updated_at=_to_datetime(item.get("updated_at")),
    )


# ---------------------------------------------------------------------------
# User_Settings serialization
# ---------------------------------------------------------------------------


def settings_to_item(settings: UserSettings) -> dict[str, Any]:
    """Serialize :class:`~core.models.UserSettings` to its DynamoDB item dict.

    The User_Settings item is the singleton ``PK = USER#{user_id}`` /
    ``SK = SETTINGS`` row (design.md, "DynamoDB single-table design"). It carries
    no GSI keys, so it never enters either sparse index. ``notification_email``
    is dropped when absent so a present key always holds a real address.
    """
    return _encode(
        _drop_none(
            {
                "PK": user_pk(settings.user_id),
                "SK": SETTINGS_SK,
                "entity": ENTITY_SETTINGS,
                "user_id": settings.user_id,
                "time_zone": settings.time_zone,
                "reporting_currencies": list(settings.reporting_currencies),
                "notification_email": settings.notification_email,
                "increase_threshold_pct": settings.increase_threshold_pct,
            }
        )
    )


def item_to_settings(item: Mapping[str, Any]) -> UserSettings:
    """Deserialize a DynamoDB item dict back into :class:`UserSettings`.

    The inverse of :func:`settings_to_item`. Missing attributes fall back to the
    documented defaults (``Asia/Kolkata`` time zone, ``("INR",)`` reporting
    currencies, the 25% Increase_Threshold), so a partially written item still
    yields a usable settings record.
    """
    currencies = item.get("reporting_currencies") or ["INR"]
    threshold = _to_int(item.get("increase_threshold_pct"))
    return UserSettings(
        user_id=item["user_id"],
        time_zone=item.get("time_zone") or DEFAULT_TIME_ZONE,
        reporting_currencies=tuple(currencies),
        notification_email=item.get("notification_email"),
        increase_threshold_pct=(
            threshold if threshold is not None else DEFAULT_INCREASE_THRESHOLD_PCT
        ),
    )


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------

_CONDITIONAL_CHECK_FAILED = "ConditionalCheckFailedException"


def _is_conditional_check_failure(err: ClientError) -> bool:
    return err.response.get("Error", {}).get("Code") == _CONDITIONAL_CHECK_FAILED


class BillRepository:
    """Single-table repository over the ``expenses`` DynamoDB table.

    Construction resolves the table name from, in order: the ``table_name``
    argument, the ``EXPENSES_TABLE`` environment variable, then
    ``DEFAULT_TABLE_NAME``. A ``dynamodb_resource`` may be injected so the
    moto-backed tests (task 9.5) can point the repository at a fake table; when
    omitted a real ``boto3`` resource is created lazily.

    All access is scoped by the leading ``USER#{user_id}`` partition key, which
    lets IAM restrict a principal to their own partition (20.3, 20.5).
    """

    def __init__(
        self,
        table_name: str | None = None,
        *,
        dynamodb_resource: Any | None = None,
        region_name: str | None = None,
    ) -> None:
        self.table_name = (
            table_name or os.environ.get(TABLE_NAME_ENV) or DEFAULT_TABLE_NAME
        )
        if dynamodb_resource is None:
            dynamodb_resource = boto3.resource("dynamodb", region_name=region_name)
        self._resource = dynamodb_resource
        self._table = dynamodb_resource.Table(self.table_name)

    # -- Bill_Record CRUD ----------------------------------------------------

    def put_bill(self, rec: BillRecord) -> None:
        """Write (or overwrite) a Bill_Record and its sparse GSI keys."""
        self._table.put_item(Item=bill_to_item(rec))

    #: ``update_bill`` recomputes the whole item, including the derived GSI keys,
    #: so a status/month/category change re-projects the record into (or out of)
    #: the indexes. The design's "recompute, do not patch" stance applies here
    #: too: a full item write is cheap at this scale and eliminates drift between
    #: attributes and their derived index keys.
    update_bill = put_bill

    def get_bill(self, user_id: str, bill_id: str) -> BillRecord | None:
        """Return one Bill_Record, or ``None`` if it does not exist."""
        resp = self._table.get_item(
            Key={"PK": user_pk(user_id), "SK": bill_sk(bill_id)}
        )
        item = resp.get("Item")
        return item_to_bill(item) if item else None

    # -- User_Settings -------------------------------------------------------

    def get_settings(self, user_id: str) -> UserSettings | None:
        """Return the User's :class:`UserSettings`, or ``None`` if never stored.

        Reads the singleton ``SETTINGS`` item of the User's partition. Callers
        that need a value regardless (e.g. the API ``GET /settings`` route)
        substitute a default ``UserSettings`` when this returns ``None``.
        """
        resp = self._table.get_item(
            Key={"PK": user_pk(user_id), "SK": SETTINGS_SK}
        )
        item = resp.get("Item")
        return item_to_settings(item) if item else None

    def put_settings(self, settings: UserSettings) -> None:
        """Upsert the User's :class:`UserSettings` (a full item overwrite).

        The item is keyed solely by the owning ``user_id`` (``PK`` / ``SK``), so
        this is an idempotent single-item write with no GSI projection.
        """
        self._table.put_item(Item=settings_to_item(settings))

    def query_user(self, user_id: str) -> list[BillRecord]:
        """Return every Bill_Record of ``user_id`` (base-table query on ``BILL#``).

        A single ``Query`` over the user's partition returns the whole dataset
        needed for a full recompute (design.md, "recompute, do not patch").
        """
        from boto3.dynamodb.conditions import Key

        items = self._query_all(
            KeyConditionExpression=Key("PK").eq(user_pk(user_id))
            & Key("SK").begins_with("BILL#")
        )
        return [item_to_bill(it) for it in items]

    def query_month(self, user_id: str, month: str) -> list[BillRecord]:
        """Return Bill_Records for one Expense_Month via GSI1, in DETAIL order.

        GSI1 pre-sorts by ``CAT#{category}#DT#{date}#BILL#{bill_id}``, the exact
        DETAIL row order of Requirement 8.4, so a period-restricted read needs no
        in-memory sort.
        """
        from boto3.dynamodb.conditions import Key

        items = self._query_all(
            IndexName=GSI1_MONTH_INDEX,
            KeyConditionExpression=Key("GSI1PK").eq(
                f"{user_pk(user_id)}#MONTH#{month}"
            ),
        )
        return [item_to_bill(it) for it in items]

    def query_biller(self, user_id: str, biller_name: str) -> list[BillRecord]:
        """Return Included Bill_Records for one biller via GSI2 (11.1).

        ``biller_name`` is normalized (trim, collapse whitespace, casefold) to
        match the stored ``GSI2PK`` so recurring-biller detection compares like
        with like (6.3).
        """
        from boto3.dynamodb.conditions import Key

        normalized = _normalize_biller(biller_name)
        items = self._query_all(
            IndexName=GSI2_BILLER_INDEX,
            KeyConditionExpression=Key("GSI2PK").eq(
                f"{user_pk(user_id)}#BILLER#{normalized}"
            ),
        )
        return [item_to_bill(it) for it in items]

    def _query_all(self, **kwargs: Any) -> list[dict[str, Any]]:
        """Run a paginated ``Query``, following ``LastEvaluatedKey`` to the end."""
        items: list[dict[str, Any]] = []
        while True:
            resp = self._table.query(**kwargs)
            items.extend(resp.get("Items", []))
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        return items

    def _scan_all(self, **kwargs: Any) -> list[dict[str, Any]]:
        """Run a paginated ``Scan``, following ``LastEvaluatedKey`` to the end.

        A full-table scan is a documented pragmatic read used only by the
        cross-User close-out sweep (:meth:`get_all_settings`). It is acceptable
        here because the deployment targets a small number of Users at
        single-household scale (design decision 10), so the whole table is a
        handful of items; there is no per-User partition to query when the
        Notification_Service must enumerate every User once an hour.
        """
        items: list[dict[str, Any]] = []
        while True:
            resp = self._table.scan(**kwargs)
            items.extend(resp.get("Items", []))
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        return items

    # -- Audit_Log -----------------------------------------------------------

    def append_audit(self, user_id: str, entry: AuditEntry, *, seq: int = 1) -> bool:
        """Append one Audit_Log entry with a conditional put on the sort key (22.1).

        The put is conditioned on the sort key not already existing, so a retried
        handler replaying the same change cannot double-append (19.6). Returns
        ``True`` when the entry was written and ``False`` when an entry with the
        same key already existed.
        """
        at = entry.at.isoformat() if isinstance(entry.at, datetime) else str(entry.at)
        sk = audit_sk(entry.bill_id, at, seq)
        item = _encode(
            _drop_none(
                {
                    "PK": user_pk(user_id),
                    "SK": sk,
                    "entity": ENTITY_AUDIT,
                    "bill_id": entry.bill_id,
                    "at": at,
                    "seq": seq,
                    "actor": entry.actor,
                    "action": entry.action,
                    "field": entry.field,
                    "previous": entry.previous,
                    "next": entry.next,
                    "reason": entry.reason,
                }
            )
        )
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(SK)",
            )
            return True
        except ClientError as err:
            if _is_conditional_check_failure(err):
                return False
            raise

    def query_audit(self, user_id: str, bill_id: str) -> list[dict[str, Any]]:
        """Return the Audit_Log entries for one Bill_Record, oldest first (22.6)."""
        from boto3.dynamodb.conditions import Key

        return self._query_all(
            KeyConditionExpression=Key("PK").eq(user_pk(user_id))
            & Key("SK").begins_with(f"AUDIT#{bill_id}#")
        )

    # -- Idempotency and duplicate claims ------------------------------------

    def claim_content_hash(
        self, user_id: str, content_hash: str, object_key: str, *, bill_id: str | None = None
    ) -> ClaimResult:
        """Atomically claim a Content_Hash for a User (2.1).

        A conditional PutItem on ``HASH#{content_hash}`` both detects and claims
        idempotency in one operation — no read-then-write race. Returns
        ``ClaimResult(claimed=True)`` when this upload owns the hash; on a
        conflict returns ``claimed=False`` with the ``existing`` item so the
        caller can link the new object key to the record that won (2.1, 2.2).
        """
        item = _encode(
            {
                "PK": user_pk(user_id),
                "SK": hash_sk(content_hash),
                "entity": ENTITY_HASH,
                "content_hash": content_hash,
                "object_keys": [object_key],
                **({"bill_id": bill_id} if bill_id is not None else {}),
            }
        )
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(SK)",
            )
            return ClaimResult(claimed=True)
        except ClientError as err:
            if _is_conditional_check_failure(err):
                existing = self._table.get_item(
                    Key={"PK": user_pk(user_id), "SK": hash_sk(content_hash)}
                ).get("Item")
                return ClaimResult(claimed=False, existing=existing)
            raise

    def link_object_key(self, user_id: str, content_hash: str, object_key: str) -> None:
        """Append an object key to an existing Content_Hash claim item (2.1, 2.2).

        Used when :meth:`claim_content_hash` reports a conflict: the byte-identical
        re-upload is linked to the already-claimed hash and processing stops, so
        totals are left unchanged.
        """
        self._table.update_item(
            Key={"PK": user_pk(user_id), "SK": hash_sk(content_hash)},
            UpdateExpression="SET object_keys = list_append("
            "if_not_exists(object_keys, :empty), :k)",
            ExpressionAttributeValues={":k": [object_key], ":empty": []},
        )

    def claim_duplicate_key(
        self, user_id: str, dup_hash: str, bill_id: str
    ) -> ClaimResult:
        """Atomically claim a Duplicate_Key for a User (6.1).

        A conditional PutItem on ``DUP#{dup_hash}``. ``claimed=True`` means this
        record owns the key; on a conflict ``claimed=False`` with the ``existing``
        item, whose ``bill_id`` is the record that owns the key — the caller sets
        the later record's Status to ``suspected_duplicate`` with ``duplicate_of``
        pointing at it (6.1).
        """
        item = _encode(
            {
                "PK": user_pk(user_id),
                "SK": dup_sk(dup_hash),
                "entity": ENTITY_DUP,
                "dup_hash": dup_hash,
                "bill_id": bill_id,
            }
        )
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(SK)",
            )
            return ClaimResult(claimed=True)
        except ClientError as err:
            if _is_conditional_check_failure(err):
                existing = self._table.get_item(
                    Key={"PK": user_pk(user_id), "SK": dup_sk(dup_hash)}
                ).get("Item")
                return ClaimResult(claimed=False, existing=existing)
            raise

    def release_duplicate_key(self, user_id: str, dup_hash: str) -> None:
        """Delete a Duplicate_Key claim so a future upload is not wrongly flagged.

        Called when the owning record is deleted (design.md, "Duplicate_Key").
        """
        self._table.delete_item(
            Key={"PK": user_pk(user_id), "SK": dup_sk(dup_hash)}
        )

    # -- Quota counter -------------------------------------------------------

    def increment_quota(
        self, user_id: str, month: str, *, limit: int = 300
    ) -> QuotaResult:
        """Atomically increment the monthly upload counter under a cap (21.1).

        A single conditional ``UpdateItem`` increments ``QUOTA#{month}.count``
        with ``ConditionExpression`` ``count < limit`` (also allowing the very
        first increment when the attribute is absent). Returns
        ``QuotaResult(allowed=True, count=new)`` on success; on the ``limit``+1th
        attempt returns ``allowed=False`` and the observed count, and the caller
        fails the upload with ``quota_exceeded`` before any paid API call (21.2).
        """
        try:
            resp = self._table.update_item(
                Key={"PK": user_pk(user_id), "SK": quota_sk(month)},
                UpdateExpression="SET #c = if_not_exists(#c, :zero) + :one, "
                "entity = :entity, #m = :month",
                ConditionExpression="attribute_not_exists(#c) OR #c < :limit",
                ExpressionAttributeNames={"#c": "count", "#m": "month"},
                ExpressionAttributeValues={
                    ":zero": 0,
                    ":one": 1,
                    ":limit": limit,
                    ":entity": ENTITY_QUOTA,
                    ":month": month,
                },
                ReturnValues="UPDATED_NEW",
            )
            new_count = _to_int(resp["Attributes"]["count"]) or 0
            return QuotaResult(allowed=True, count=new_count)
        except ClientError as err:
            if _is_conditional_check_failure(err):
                current = self._table.get_item(
                    Key={"PK": user_pk(user_id), "SK": quota_sk(month)}
                ).get("Item", {})
                return QuotaResult(allowed=False, count=_to_int(current.get("count")) or limit)
            raise

    # -- Sheet publish guard -------------------------------------------------

    def bump_pending_version(self, user_id: str) -> int:
        """Increment ``SHEET.pending_version`` and return the new value.

        Every mutation (create, correct, delete, status change) bumps the pending
        version and enqueues a publish message; the publisher then races to claim
        the slot for that version (7.6, design.md publish guard).
        """
        resp = self._table.update_item(
            Key={"PK": user_pk(user_id), "SK": ENTITY_SHEET},
            UpdateExpression="SET pending_version = if_not_exists(pending_version, :zero) "
            "+ :one, entity = :entity",
            ExpressionAttributeValues={
                ":zero": 0,
                ":one": 1,
                ":entity": ENTITY_SHEET,
            },
            ReturnValues="UPDATED_NEW",
        )
        return _to_int(resp["Attributes"]["pending_version"]) or 0

    def claim_publish_slot(self, user_id: str, version: int) -> bool:
        """Claim the publish slot for ``version`` with a monotonic guard (7.8).

        Sets ``SHEET.published_version = version`` only when the currently
        published version is strictly less (or absent). A run carrying a stale
        ``version`` fails the condition and returns ``False`` without writing, so
        an older snapshot can never overwrite a newer one — two concurrent runs
        converge on the later state (7.8).
        """
        try:
            self._table.update_item(
                Key={"PK": user_pk(user_id), "SK": ENTITY_SHEET},
                UpdateExpression="SET published_version = :v, entity = :entity",
                ConditionExpression="attribute_not_exists(published_version) "
                "OR published_version < :v",
                ExpressionAttributeValues={":v": version, ":entity": ENTITY_SHEET},
            )
            return True
        except ClientError as err:
            if _is_conditional_check_failure(err):
                return False
            raise

    # -- Monthly_Close_Out (Notification_Service, Requirement 18) ------------

    def get_all_settings(self) -> list[UserSettings]:
        """Return the :class:`UserSettings` of every User (Notification_Service).

        The close-out schedule fires hourly and must enumerate every User to find
        those whose local time is the send hour (18.1). There is no partition to
        query across Users, so this is a documented full-table :meth:`_scan_all`
        filtered to the singleton ``SETTINGS`` items — cheap at single-household
        scale (design decision 10). Users without a stored ``SETTINGS`` item
        simply do not appear and therefore receive no close-out.
        """
        from boto3.dynamodb.conditions import Attr

        items = self._scan_all(FilterExpression=Attr("entity").eq(ENTITY_SETTINGS))
        return [item_to_settings(it) for it in items]

    def get_closeout_marker(
        self, user_id: str, month: str
    ) -> Mapping[str, Any] | None:
        """Return the ``CLOSEOUT#{month}`` marker item, or ``None`` if unsent (18.1).

        A present marker means a Monthly_Close_Out was already sent (or the month
        was already closed with no Included Bill_Record) for ``month``, so a
        later record landing in ``month`` is a ``late_arrival`` (18.5).
        """
        resp = self._table.get_item(
            Key={"PK": user_pk(user_id), "SK": closeout_sk(month)}
        )
        return resp.get("Item")

    def claim_closeout_marker(
        self, user_id: str, month: str, *, at: datetime | None = None
    ) -> bool:
        """Conditionally create the ``CLOSEOUT#{month}`` marker (18.1 exactly-once).

        A conditional ``PutItem`` on ``CLOSEOUT#{month}``: returns ``True`` when
        this call created the marker and therefore owns the send for ``month``,
        and ``False`` when a marker already existed. Because the create is
        conditional on the sort key not existing, a double-fired schedule (or two
        concurrent invocations) can win the claim at most once, which is what
        makes the Monthly_Close_Out exactly-once even though the schedule polls
        hourly. ``at`` records the claim instant for audit; it defaults to unset.
        """
        item = _encode(
            _drop_none(
                {
                    "PK": user_pk(user_id),
                    "SK": closeout_sk(month),
                    "entity": ENTITY_CLOSEOUT,
                    "user_id": user_id,
                    "month": month,
                    "sent_at": at,
                }
            )
        )
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(SK)",
            )
            return True
        except ClientError as err:
            if _is_conditional_check_failure(err):
                return False
            raise
