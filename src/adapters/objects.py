"""S3 object access for the receipt-to-spreadsheet feature (adapter layer).

This is the only place S3 is touched. It is thin and imperative: it reads and
writes object bytes, computes a streaming SHA-256, copies the published sheet
atomically, and mints presigned URLs. No decision about money, months,
ordering, or duplicates lives here — that all belongs in ``core``.

``boto3`` is permitted here because this is the adapter layer (design.md,
"Module boundaries"). Integration-tested with moto.

Validates: Requirements 1.7 (presigned upload scoped to ``uploads/{user_id}/``),
15.6 (hard-delete the stored image), 20.4 (encrypt objects at rest), and 20.6
(presigned URL limited to write access, the caller's prefix, and a 15-minute
lifetime).
"""

from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
from typing import Any, Mapping

import boto3

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: The accepted upload media types (Requirement 1.3). A presigned upload is
#: pinned to exactly one of these, selected from the requested file extension.
ACCEPTED_CONTENT_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/heic", "application/pdf"}
)

#: File-extension → media type mapping used to pin the ``Content-Type`` of a
#: presigned upload to a member of :data:`ACCEPTED_CONTENT_TYPES`.
_EXT_TO_CONTENT_TYPE: Mapping[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".heic": "image/heic",
    ".pdf": "application/pdf",
}

#: Maximum accepted upload size, 10 MB (Requirement 1.5). Enforced as the upper
#: bound of the presigned-POST ``content-length-range`` condition (20.6).
MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024

#: Presigned upload (PUT/POST) lifetime, 15 minutes (Requirement 20.6).
PRESIGN_PUT_EXPIRY_SECONDS: int = 900

#: Presigned download (GET) lifetime, 5 minutes.
PRESIGN_GET_EXPIRY_SECONDS: int = 300

#: Server-side encryption applied to every object this adapter writes so data is
#: encrypted at rest (Requirement 20.4). Bucket default encryption is the
#: authoritative control; this makes the intent explicit on each write.
_SSE_ALGORITHM: str = "AES256"

#: Chunk size for the streaming SHA-256 read (Requirement 1.2), 1 MiB.
_HASH_CHUNK_BYTES: int = 1024 * 1024


class UnsupportedExtensionError(ValueError):
    """Raised when a presigned upload is requested for an unaccepted extension.

    Enforces the accepted media-type set at presign time (Requirement 1.3): only
    ``.jpg``/``.jpeg``, ``.png``, ``.heic``, and ``.pdf`` map to a pinned
    ``Content-Type`` in :data:`ACCEPTED_CONTENT_TYPES`.
    """

    def __init__(self, ext: str) -> None:
        self.ext = ext
        allowed = ", ".join(sorted(_EXT_TO_CONTENT_TYPE))
        super().__init__(
            f"extension {ext!r} is not accepted; allowed extensions are: {allowed}"
        )


# ---------------------------------------------------------------------------
# ULID (inline, no new dependency)
# ---------------------------------------------------------------------------

#: Crockford Base32 alphabet used by ULID (excludes I, L, O, U).
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class _UlidFactory:
    """Monotonic ULID generator.

    A ULID is a 128-bit value: a 48-bit millisecond timestamp followed by 80
    bits of randomness, rendered as 26 Crockford Base32 characters. The
    lexicographic order of the text equals the chronological order, which is why
    a ULID is used as the Bill_Record identifier — it gives the Sheet_Generator
    a total tie-break on the ``DETAIL`` sort key (design.md, Requirement 8.4).

    Generation is monotonic within a process: two ULIDs minted in the same
    millisecond keep ascending order by incrementing the random component rather
    than drawing fresh randomness, so ordering never depends on the RNG. Guarded
    by a lock for thread safety.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_ms: int = -1
        self._last_rand: int = 0

    def new(self) -> str:
        with self._lock:
            now_ms = int(time.time() * 1000)
            if now_ms == self._last_ms:
                # Same millisecond: increment the 80-bit randomness to preserve
                # monotonic order. Overflow is astronomically unlikely, but if it
                # happens, advance the timestamp by one millisecond.
                self._last_rand += 1
                if self._last_rand >= (1 << 80):
                    self._last_ms += 1
                    self._last_rand = secrets.randbits(80)
            else:
                self._last_ms = max(now_ms, self._last_ms + 1) if self._last_ms >= 0 else now_ms
                self._last_rand = secrets.randbits(80)
            value = (self._last_ms << 80) | self._last_rand
        return self._encode(value)

    @staticmethod
    def _encode(value: int) -> str:
        chars = [""] * 26
        for i in range(25, -1, -1):
            chars[i] = _CROCKFORD[value & 0x1F]
            value >>= 5
        return "".join(chars)


_ULID = _UlidFactory()


def generate_ulid() -> str:
    """Return a new monotonic 26-character Crockford Base32 ULID."""
    return _ULID.new()


# ---------------------------------------------------------------------------
# Object store
# ---------------------------------------------------------------------------


class ObjectStore:
    """S3 read/write/presign operations over the uploads and sheets buckets.

    Bucket names default to the ``UPLOADS_BUCKET`` and ``SHEETS_BUCKET``
    environment variables and may be overridden through the constructor (useful
    for moto-backed tests). A ``boto3`` S3 client may be injected; otherwise one
    is created lazily on first use.

    The generic object operations (:meth:`get_object_stream`, :meth:`get_range`,
    :meth:`sha256_of_object`, :meth:`put_object`, :meth:`copy_object`,
    :meth:`delete_object`) take an optional ``bucket`` argument. When omitted
    they act on the uploads bucket, which is where ingestion reads magic bytes,
    computes the Content_Hash, and hard-deletes a stored image (Requirements
    1.2, 15.6). The Sheet_Generator passes ``bucket=self.sheets_bucket`` for the
    atomic publish (design.md, Requirement 7.7).
    """

    def __init__(
        self,
        *,
        s3_client: Any | None = None,
        uploads_bucket: str | None = None,
        sheets_bucket: str | None = None,
    ) -> None:
        self._s3 = s3_client
        self.uploads_bucket = uploads_bucket or os.environ.get("UPLOADS_BUCKET")
        self.sheets_bucket = sheets_bucket or os.environ.get("SHEETS_BUCKET")

    @property
    def s3(self) -> Any:
        """The S3 client, created lazily so import never requires credentials."""
        if self._s3 is None:
            self._s3 = boto3.client("s3")
        return self._s3

    def _resolve_bucket(self, bucket: str | None) -> str:
        resolved = bucket or self.uploads_bucket
        if not resolved:
            raise ValueError(
                "no bucket given and UPLOADS_BUCKET is not configured"
            )
        return resolved

    # -- Reads --------------------------------------------------------------

    def get_object_stream(self, key: str, *, bucket: str | None = None) -> Any:
        """Return the streaming ``Body`` of the object at ``key``.

        The caller is responsible for reading and closing the stream. Used by
        ingestion to read object bytes without buffering the whole file.
        """
        resolved = self._resolve_bucket(bucket)
        response = self.s3.get_object(Bucket=resolved, Key=key)
        return response["Body"]

    def get_range(
        self, key: str, start: int, end: int, *, bucket: str | None = None
    ) -> bytes:
        """Return the byte range ``[start, end]`` (inclusive) of an object.

        Used for the cheap magic-byte check on the first bytes of an upload
        before any paid API call (design.md Ingestion_Service, e.g.
        ``get_range(key, 0, 11)`` for the first 12 bytes). ``end`` is inclusive,
        matching the HTTP ``Range`` header semantics.
        """
        resolved = self._resolve_bucket(bucket)
        response = self.s3.get_object(
            Bucket=resolved, Key=key, Range=f"bytes={start}-{end}"
        )
        body = response["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def sha256_of_object(self, key: str, *, bucket: str | None = None) -> str:
        """Return the hex SHA-256 of the object bytes, read in a stream.

        This is the Content_Hash used for idempotency (Requirement 1.2, 2.1).
        The object is read in fixed-size chunks so a large file never lands in
        memory all at once.
        """
        resolved = self._resolve_bucket(bucket)
        response = self.s3.get_object(Bucket=resolved, Key=key)
        body = response["Body"]
        digest = hashlib.sha256()
        try:
            while True:
                chunk = body.read(_HASH_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
        finally:
            body.close()
        return digest.hexdigest()

    # -- Writes -------------------------------------------------------------

    def put_object(
        self,
        key: str,
        body: bytes | str,
        content_type: str | None = None,
        *,
        bucket: str | None = None,
    ) -> None:
        """Write ``body`` to ``key`` with server-side encryption (Requirement 20.4).

        ``body`` may be ``bytes`` or ``str``; a ``str`` is encoded as UTF-8,
        which is how the rendered Consolidated_Sheet is written to the temp key
        during publish (design.md Sheet_Generator).
        """
        resolved = self._resolve_bucket(bucket)
        payload = body.encode("utf-8") if isinstance(body, str) else body
        params: dict[str, Any] = {
            "Bucket": resolved,
            "Key": key,
            "Body": payload,
            "ServerSideEncryption": _SSE_ALGORITHM,
        }
        if content_type is not None:
            params["ContentType"] = content_type
        self.s3.put_object(**params)

    def copy_object(
        self,
        src_key: str,
        dst_key: str,
        *,
        bucket: str | None = None,
        src_bucket: str | None = None,
    ) -> None:
        """Copy ``src_key`` onto ``dst_key`` in a single S3 operation.

        This is the atomic publish step (Requirement 7.7): the rendered sheet is
        written to a temp key, then copied onto ``sheets/{user_id}/expenses.csv``
        so a reader sees either the old or the new complete file, never a partial
        one. ``src_bucket`` defaults to the destination bucket. Server-side
        encryption is re-asserted on the destination (Requirement 20.4).
        """
        resolved = self._resolve_bucket(bucket)
        source_bucket = src_bucket or resolved
        self.s3.copy_object(
            Bucket=resolved,
            Key=dst_key,
            CopySource={"Bucket": source_bucket, "Key": src_key},
            ServerSideEncryption=_SSE_ALGORITHM,
        )

    def delete_object(self, key: str, *, bucket: str | None = None) -> None:
        """Hard-delete the object at ``key``.

        Used to remove a published temp key after an atomic copy and to
        hard-delete a stored image on User request while the Bill_Record is
        retained (Requirement 15.6).
        """
        resolved = self._resolve_bucket(bucket)
        self.s3.delete_object(Bucket=resolved, Key=key)

    # -- Presigning ---------------------------------------------------------

    def presign_put(self, user_id: str, ext: str) -> dict[str, Any]:
        """Mint a presigned POST for a single upload by the requesting User.

        Returns ``{"url": ..., "fields": {...}, "key": ...}``. The object key is
        pinned to ``uploads/{user_id}/{ulid}{ext}`` (Requirements 1.7, 20.6), so
        the User can only write within their own prefix. The policy conditions
        pin the exact key and ``Content-Type`` (a member of
        :data:`ACCEPTED_CONTENT_TYPES` selected from ``ext``) and cap the body at
        ``content-length-range`` ``[1, 10 MB]`` (Requirements 1.3, 1.5). The URL
        expires after 15 minutes (Requirement 20.6).

        A presigned POST is used rather than a presigned PUT because only POST
        policies can enforce a ``Content-Length`` range and a ``Content-Type``
        condition. ``ext`` outside the accepted set raises
        :class:`UnsupportedExtensionError`.
        """
        if not self.uploads_bucket:
            raise ValueError("UPLOADS_BUCKET is not configured")

        normalized_ext = ext.lower()
        content_type = _EXT_TO_CONTENT_TYPE.get(normalized_ext)
        if content_type is None:
            raise UnsupportedExtensionError(ext)

        key = f"uploads/{user_id}/{generate_ulid()}{normalized_ext}"

        fields: dict[str, Any] = {
            "Content-Type": content_type,
            "x-amz-server-side-encryption": _SSE_ALGORITHM,
        }
        conditions: list[Any] = [
            {"Content-Type": content_type},
            {"x-amz-server-side-encryption": _SSE_ALGORITHM},
            ["content-length-range", 1, MAX_UPLOAD_BYTES],
        ]

        presigned = self.s3.generate_presigned_post(
            Bucket=self.uploads_bucket,
            Key=key,
            Fields=fields,
            Conditions=conditions,
            ExpiresIn=PRESIGN_PUT_EXPIRY_SECONDS,
        )
        return {"url": presigned["url"], "fields": presigned["fields"], "key": key}

    def presign_get(self, key: str, *, bucket: str | None = None) -> str:
        """Mint a read-only presigned GET URL for a single object.

        Defaults to the sheets bucket, where the published ``expenses.csv``
        lives (design.md API_Service ``GET /sheet``). The URL grants read of
        exactly one object and expires after 5 minutes.
        """
        resolved = bucket or self.sheets_bucket
        if not resolved:
            raise ValueError("no bucket given and SHEETS_BUCKET is not configured")
        return self.s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": resolved, "Key": key},
            ExpiresIn=PRESIGN_GET_EXPIRY_SECONDS,
        )
