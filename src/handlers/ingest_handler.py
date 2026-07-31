"""Ingestion_Service Lambda entry point (design.md, "Ingestion_Service").

Triggered by S3 ``ObjectCreated:*`` events under ``uploads/`` delivered through
the ``ingest-queue`` SQS queue. A handler is orchestration only: it parses the
event, calls the adapters (:class:`adapters.ddb.BillRepository`,
:class:`adapters.objects.ObjectStore`) and the ``core`` layer, and hands off to
the ``extract-queue``. Every decision about money, months, ordering, and
duplicates lives in ``core`` — never here (design.md, "Module boundaries").

The whole point of :func:`ingest_object` is to run the cheap guards **before**
any paid API call: it validates the key prefix, the object size, and the media
type (cross-checked against the first bytes), computes the Content_Hash, claims
idempotency, and enforces the monthly quota. Only when every guard passes is a
Bill_Record created at Status ``processing`` and exactly one ``extract-queue``
message enqueued (Requirement 21: no Textract/Bedrock call until every guard
passes).

Validates: Requirements 1.1 (create Bill_Record at ``processing`` and record the
object key, timestamp, and owner), 1.2 (compute and store the Content_Hash),
1.3/1.4 (accepted media types; reject others as ``unsupported_media_type``),
1.5 (>10 MB → ``object_too_large``), 1.6 (invoke extraction exactly once),
2.1/2.2 (idempotent hash claim; link the object key on conflict and stop),
2.3 (a redelivered upload event yields the same Bill_Record set), 21.2 (quota
exhaustion → ``quota_exceeded`` with no extraction).
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol
from urllib.parse import unquote_plus

import boto3

from adapters.ddb import BillRepository
from adapters.objects import ObjectStore, generate_ulid
from core.models import (
    BillRecord,
    DocumentType,
    ExtractedFields,
    IngestOutcome,
    Status,
)
from core.status import AuditEntry
from obs import log_safe

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Accepted upload media types (Requirement 1.3). A ``Content-Type`` outside
#: this set — or one that disagrees with the object's magic bytes — is rejected
#: as ``unsupported_media_type`` (1.4).
ACCEPTED_CONTENT_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/heic", "application/pdf"}
)

#: Maximum accepted upload size, 10 MB (Requirement 1.5).
MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024

#: Number of leading bytes read for the magic-byte cross-check (design.md,
#: "first 12 bytes read via a ranged GetObject").
MAGIC_BYTE_COUNT: int = 12

#: ``uploads/{user_id}/{rest}`` — the only key shape the Ingestion_Service
#: accepts (Requirement 1.1). ``user_id`` may not contain a ``/``; ``rest`` must
#: be a non-empty object name.
_KEY_PATTERN = re.compile(r"^uploads/(?P<user_id>[^/]+)/(?P<rest>.+)$")

#: Environment variable holding the ``extract-queue`` URL used by the default
#: queue sender. Overridable by injecting a ``queue`` into :func:`ingest_object`.
EXTRACT_QUEUE_URL_ENV: str = "EXTRACT_QUEUE_URL"

# -- Terminal failure reasons (glossary / design.md Ingestion_Service) --------
REASON_INVALID_KEY: str = "invalid_object_key"
REASON_OBJECT_TOO_LARGE: str = "object_too_large"
REASON_UNSUPPORTED_MEDIA_TYPE: str = "unsupported_media_type"
REASON_QUOTA_EXCEEDED: str = "quota_exceeded"
#: Not a failure — a byte-identical re-upload linked to the record that won the
#: Content_Hash claim (2.1, 2.2).
REASON_DUPLICATE_CONTENT_HASH: str = "duplicate_content_hash"


# ---------------------------------------------------------------------------
# Magic-byte sniffing (cheap, before any paid API call)
# ---------------------------------------------------------------------------

#: ``ftyp`` compatible brands that identify a HEIF/HEIC image. The brand sits in
#: bytes 8..12, immediately after the ``ftyp`` box type in bytes 4..8.
_HEIC_BRANDS: frozenset[bytes] = frozenset(
    {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1"}
)


def sniff_media_type(head: bytes) -> str | None:
    """Classify a media type from the leading magic bytes, or ``None``.

    Recognizes the four accepted types (Requirement 1.3):

    * JPEG — ``FF D8 FF``
    * PNG  — ``89 50 4E 47``
    * PDF  — ``25 50 44 46`` (``%PDF``)
    * HEIC — an ISO base-media ``ftyp`` box at offset 4 whose brand at offset 8
      is a known HEIF brand.

    Returns ``None`` when the bytes match none of these, which the caller treats
    as ``unsupported_media_type``. Total over any input length.
    """
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:4] == b"\x89PNG":
        return "image/png"
    if head[:4] == b"%PDF":
        return "application/pdf"
    if len(head) >= MAGIC_BYTE_COUNT and head[4:8] == b"ftyp" and head[8:12] in _HEIC_BRANDS:
        return "image/heic"
    return None


def _normalize_content_type(content_type: str | None) -> str:
    """Return the bare, lower-cased media type without parameters."""
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


# ---------------------------------------------------------------------------
# Queue sender
# ---------------------------------------------------------------------------


class QueueSender(Protocol):
    """Minimal interface the ingestion path needs to hand off to extraction.

    Kept as a ``Protocol`` so a test can inject a fake recorder and the handler
    never needs a real SQS client to exercise the guard logic.
    """

    def send(
        self, *, body: Mapping[str, Any], dedup_id: str, group_id: str
    ) -> None: ...


class ExtractQueueSender:
    """Default :class:`QueueSender` that posts to the ``extract-queue`` via SQS.

    The queue URL comes from the ``EXTRACT_QUEUE_URL`` environment variable
    unless supplied explicitly. Every message carries
    ``MessageDeduplicationId = content_hash`` so a redelivered upload collapses
    to one extraction (Requirements 1.6, 2.3), and ``MessageGroupId = user_id``
    keeps a user's messages ordered on the FIFO queue. The ``boto3`` client is
    created lazily so importing this module never requires AWS credentials.
    """

    def __init__(
        self, queue_url: str | None = None, *, sqs_client: Any | None = None
    ) -> None:
        self.queue_url = queue_url or os.environ.get(EXTRACT_QUEUE_URL_ENV)
        self._sqs = sqs_client

    @property
    def sqs(self) -> Any:
        if self._sqs is None:
            self._sqs = boto3.client("sqs")
        return self._sqs

    def send(
        self, *, body: Mapping[str, Any], dedup_id: str, group_id: str
    ) -> None:
        if not self.queue_url:
            raise ValueError(f"{EXTRACT_QUEUE_URL_ENV} is not configured")
        self.sqs.send_message(
            QueueUrl=self.queue_url,
            MessageBody=json.dumps(body, separators=(",", ":")),
            MessageDeduplicationId=dedup_id,
            MessageGroupId=group_id,
        )


# ---------------------------------------------------------------------------
# Core ingestion (one object)
# ---------------------------------------------------------------------------


def _quota_month(uploaded_at: datetime) -> str:
    """The ``YYYY-MM`` quota bucket for an upload instant (design QUOTA#{month})."""
    return uploaded_at.strftime("%Y-%m")


def _new_bill(
    *,
    bill_id: str,
    user_id: str,
    key: str,
    content_hash: str | None,
    uploaded_at: datetime,
    status: Status,
    reason: str | None,
) -> BillRecord:
    """Build a Bill_Record shell.

    At ingestion the document has not been read yet, so ``fields`` carries a
    placeholder ``document_type`` that the Extraction_Service overwrites. The
    record records the object key, the upload timestamp, and the owning User
    (Requirement 1.1) plus the Content_Hash (1.2).
    """
    return BillRecord(
        bill_id=bill_id,
        user_id=user_id,
        status=status,
        fields=ExtractedFields(document_type=DocumentType.RECEIPT),
        uploaded_at=uploaded_at,
        content_hash=content_hash,
        object_keys=(key,),
        reason=reason,
        attempts=0,
        created_at=uploaded_at,
        updated_at=uploaded_at,
    )


def _persist_failure(
    *,
    repo: BillRepository,
    user_id: str,
    key: str,
    content_hash: str | None,
    uploaded_at: datetime,
    reason: str,
) -> IngestOutcome:
    """Create a ``failed`` Bill_Record with ``reason``, audit it, and stop (1.4, 1.5, 21.2)."""
    bill_id = generate_ulid()
    rec = _new_bill(
        bill_id=bill_id,
        user_id=user_id,
        key=key,
        content_hash=content_hash,
        uploaded_at=uploaded_at,
        status=Status.FAILED,
        reason=reason,
    )
    repo.put_bill(rec)
    repo.append_audit(
        user_id,
        AuditEntry(
            bill_id=bill_id,
            action="status_change",
            field="status",
            previous="",
            next=Status.FAILED.value,
            actor="system",
            reason=reason,
            at=uploaded_at,
        ),
    )
    log_safe.log_event(
        bill_id=bill_id,
        status=Status.FAILED.value,
        stage="ingestion",
        error_code=reason,
        user=log_safe.pseudonymize_user(user_id),
    )
    log_safe.emit_metric(log_safe.METRIC_BILLS_FAILED, 1)
    return IngestOutcome(
        bill_id=bill_id, status=Status.FAILED, reason=reason, enqueued=False
    )


def ingest_object(
    key: str,
    size_bytes: int,
    content_type: str,
    uploaded_at: datetime,
    repo: BillRepository,
    objects: ObjectStore,
    *,
    queue: QueueSender | None = None,
) -> IngestOutcome:
    """Ingest one uploaded object, running every guard in design order.

    The guards run in exactly the order design.md ("Ingestion_Service") lays out,
    and **no paid API call is made until all of them pass**:

    1. Parse ``user_id`` from ``uploads/{user_id}/…``; a non-matching key is
       rejected without persisting anything (Requirement 1.1).
    2. ``size_bytes > 10 MB`` → ``failed`` / ``object_too_large`` (1.5).
    3. ``content_type`` must be an accepted media type *and* agree with the first
       ``MAGIC_BYTE_COUNT`` magic bytes read via a ranged GetObject; otherwise
       ``failed`` / ``unsupported_media_type`` (1.3, 1.4).
    4. Compute the SHA-256 Content_Hash over the object bytes (1.2).
    5. Conditionally claim the Content_Hash. On conflict, link this object key to
       the record that won and stop — totals are left unchanged (2.1, 2.2, 2.3).
    6. Atomically increment the monthly quota; on failure → ``failed`` /
       ``quota_exceeded`` with no extraction (21.2).

    Only then is a Bill_Record created at ``processing``, an Audit_Log entry
    appended, and exactly one ``extract-queue`` message enqueued with
    ``MessageDeduplicationId = content_hash`` (1.1, 1.6, 2.3).

    :param queue: The extraction queue sender; a default :class:`ExtractQueueSender`
        reading ``EXTRACT_QUEUE_URL`` is used when omitted (injectable for tests).
    """
    log_safe.emit_metric(log_safe.METRIC_UPLOADS_RECEIVED, 1)

    # 1. Key prefix parse (1.1). An unparseable key has no owning User, so there
    # is nothing to persist; report a terminal failure the batch must not retry.
    match = _KEY_PATTERN.match(key)
    if match is None:
        return IngestOutcome(
            bill_id=generate_ulid(),
            status=Status.FAILED,
            reason=REASON_INVALID_KEY,
            enqueued=False,
        )
    user_id = match.group("user_id")

    # 2. Size guard (1.5).
    if size_bytes > MAX_UPLOAD_BYTES:
        return _persist_failure(
            repo=repo,
            user_id=user_id,
            key=key,
            content_hash=None,
            uploaded_at=uploaded_at,
            reason=REASON_OBJECT_TOO_LARGE,
        )

    # 3. Media-type guard (1.3, 1.4): declared type must be accepted AND match
    # the magic bytes, because Content-Type is client-supplied on a presigned PUT.
    declared = _normalize_content_type(content_type)
    head = objects.get_range(key, 0, MAGIC_BYTE_COUNT - 1)
    detected = sniff_media_type(head)
    if declared not in ACCEPTED_CONTENT_TYPES or detected is None or detected != declared:
        return _persist_failure(
            repo=repo,
            user_id=user_id,
            key=key,
            content_hash=None,
            uploaded_at=uploaded_at,
            reason=REASON_UNSUPPORTED_MEDIA_TYPE,
        )

    # 4. Content_Hash (1.2).
    content_hash = objects.sha256_of_object(key)

    # 5. Idempotent hash claim (2.1, 2.2, 2.3).
    bill_id = generate_ulid()
    claim = repo.claim_content_hash(user_id, content_hash, key, bill_id=bill_id)
    if not claim.claimed:
        # A byte-identical re-upload: link the new key to the record that won and
        # stop, leaving every total unchanged (2.2).
        repo.link_object_key(user_id, content_hash, key)
        existing_bill_id = (
            str(claim.existing.get("bill_id"))
            if claim.existing and claim.existing.get("bill_id") is not None
            else bill_id
        )
        existing = repo.get_bill(user_id, existing_bill_id)
        status = existing.status if existing is not None else Status.PROCESSING
        log_safe.log_event(
            bill_id=existing_bill_id,
            status=status.value,
            stage="ingestion",
            error_code=REASON_DUPLICATE_CONTENT_HASH,
            user=log_safe.pseudonymize_user(user_id),
        )
        return IngestOutcome(
            bill_id=existing_bill_id,
            status=status,
            reason=REASON_DUPLICATE_CONTENT_HASH,
            enqueued=False,
        )

    # 6. Quota guard (21.2) — the last guard before any paid API call.
    quota = repo.increment_quota(user_id, _quota_month(uploaded_at))
    if not quota.allowed:
        return _persist_failure(
            repo=repo,
            user_id=user_id,
            key=key,
            content_hash=content_hash,
            uploaded_at=uploaded_at,
            reason=REASON_QUOTA_EXCEEDED,
        )

    # 7. Every guard passed: create the Bill_Record at ``processing``, audit it,
    # and enqueue exactly one extraction message (1.1, 1.6, 2.3).
    rec = _new_bill(
        bill_id=bill_id,
        user_id=user_id,
        key=key,
        content_hash=content_hash,
        uploaded_at=uploaded_at,
        status=Status.PROCESSING,
        reason=None,
    )
    repo.put_bill(rec)
    repo.append_audit(
        user_id,
        AuditEntry(
            bill_id=bill_id,
            action="status_change",
            field="status",
            previous="",
            next=Status.PROCESSING.value,
            actor="system",
            reason=None,
            at=uploaded_at,
        ),
    )

    sender = queue if queue is not None else ExtractQueueSender()
    sender.send(
        body={
            "user_id": user_id,
            "bill_id": bill_id,
            "object_key": key,
            "content_hash": content_hash,
            "bucket": objects.uploads_bucket,
        },
        dedup_id=content_hash,
        group_id=user_id,
    )

    log_safe.log_event(
        bill_id=bill_id,
        status=Status.PROCESSING.value,
        stage="ingestion",
        user=log_safe.pseudonymize_user(user_id),
    )
    return IngestOutcome(
        bill_id=bill_id, status=Status.PROCESSING, reason=None, enqueued=True
    )


# ---------------------------------------------------------------------------
# Lambda entry point (SQS → S3 records, partial-batch reporting)
# ---------------------------------------------------------------------------

#: The response shape SQS expects for partial-batch failure reporting: the ids
#: of the messages that must be retried (AWS ``ReportBatchItemFailures``).
BatchResponse = dict[str, list[dict[str, str]]]


def _parse_uploaded_at(raw: Any) -> datetime:
    """Parse an S3 ``eventTime`` to a tz-aware UTC datetime, defaulting to now."""
    if not raw:
        return datetime.now(timezone.utc)
    text = str(raw)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def handle(
    event: Mapping[str, Any],
    ctx: Any = None,
    *,
    repo: BillRepository | None = None,
    objects: ObjectStore | None = None,
    queue: QueueSender | None = None,
) -> BatchResponse:
    """SQS entry point carrying S3 ``ObjectCreated`` records.

    Each SQS record wraps an S3 event notification. A record is processed
    independently; the ``Content-Type`` and size come from the object's S3
    metadata (a ``HeadObject``) because the S3 event itself does not carry the
    media type, and it is client-supplied on a presigned upload anyway.

    Any record that raises is reported in ``batchItemFailures`` so SQS redelivers
    only the failed messages (partial-batch reporting) rather than the whole
    batch, which keeps successful ingestions from being replayed.
    """
    repo = repo if repo is not None else BillRepository()
    objects = objects if objects is not None else ObjectStore()
    queue = queue if queue is not None else ExtractQueueSender()

    failures: list[dict[str, str]] = []

    for record in event.get("Records", []):
        message_id = record.get("messageId", "")
        try:
            body = json.loads(record["body"])
            for s3_record in body.get("Records", []):
                s3 = s3_record["s3"]
                bucket = s3["bucket"]["name"]
                key = unquote_plus(s3["object"]["key"])
                size_bytes = int(s3["object"].get("size", 0))
                uploaded_at = _parse_uploaded_at(s3_record.get("eventTime"))
                head = objects.s3.head_object(Bucket=bucket, Key=key)
                content_type = head.get("ContentType", "")
                ingest_object(
                    key,
                    size_bytes,
                    content_type,
                    uploaded_at,
                    repo,
                    objects,
                    queue=queue,
                )
        except Exception:  # noqa: BLE001 — one poison record must not fail the batch
            if message_id:
                failures.append({"itemIdentifier": message_id})

    return {"batchItemFailures": failures}
