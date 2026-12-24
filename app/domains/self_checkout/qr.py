"""Kiosk QR payload validation and Ed25519 signature verification."""

import base64
import binascii
import json
import re
from datetime import datetime, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.core.config import settings
from app.domains.self_checkout.errors import SelfCheckoutError
from app.domains.self_checkout.schemas import QrPayload

QR_VERSION = 1 # I don't really understand why this is in the request body. Keeping it coz it's the API contract mentioned.

_READER_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{1,64}$") # only allows _, : and - in `reader_id` field
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$") # allows _ and - in `nonce` field
_BARCODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$") # only allows 


def validate_qr_payload(
    payload: QrPayload, *, now: datetime | None = None
) -> None:
    """Validate version, timestamp, reader/nonce shape, and scanned items."""

    if payload.version != QR_VERSION:
        raise SelfCheckoutError(
            400,
            "unsupported_qr_version",
            f"Unsupported QR version: {payload.version}",
        )

    if not _READER_ID_RE.fullmatch(payload.reader_id):
        raise SelfCheckoutError(400, "invalid_qr_payload", "Invalid reader_id")

    if not _NONCE_RE.fullmatch(payload.nonce):
        raise SelfCheckoutError(400, "invalid_qr_payload", "Invalid QR nonce")

    if len(payload.items) > settings.SELF_CHECKOUT_MAX_ITEMS:
        raise SelfCheckoutError(
            400,
            "too_many_items",
            f"At most {settings.SELF_CHECKOUT_MAX_ITEMS} books may be scanned at once",
        )

    if payload.expires_at <= payload.issued_at:
        raise SelfCheckoutError(
            400, "invalid_qr_payload", "QR expiry must be after issue time"
        )

    current = now or datetime.now(timezone.utc)
    current_ts = int(current.timestamp())
    skew = settings.SELF_CHECKOUT_QR_CLOCK_SKEW_SECONDS

    # If the kiosk's clock is running ahead of the server's clock
    # (say by 2–5 seconds), then at the moment the QR appears and the user
    # scans it, the server's now is still behind the kiosk's issued_at.
    # Without the skew tolerance, the server would wrongly reject a legitimate,
    # just-generated QR as "from the future".
    if payload.issued_at > current_ts + skew:
        raise SelfCheckoutError(400, "invalid_qr_payload", "QR timestamp is in the future")

    # Sanity cap on claimed lifetime; guards against misconfigured kiosks.
    if (
        payload.expires_at - payload.issued_at
        > settings.SELF_CHECKOUT_QR_MAX_TTL_SECONDS
    ):
        raise SelfCheckoutError(
            400,
            "invalid_qr_payload",
            "QR validity window exceeds the maximum allowed lifetime",
        )

    # Expiry is signed by the kiosk and driven by its rotation window, not by
    # a server-side TTL. At the exact expiry second the QR is already stale.
    if current_ts >= payload.expires_at:
        raise SelfCheckoutError(400, "qr_expired", "QR code has expired")

    seen: set[str] = set()
    for item in payload.items:
        if not _BARCODE_RE.fullmatch(item):
            raise SelfCheckoutError(
                400,
                "invalid_book_identifier",
                f"Malformed book identifier: {item!r}",
            )
        # I am not sure if the item id can be the same? I think we are considering `external_id`
        # as the item id... @Adarsh-P-A, confirm this and make the change. I'm gonna keep it
        # no duplicates as of now. If not, consider removing this next few lines.
        if item in seen:
            raise SelfCheckoutError(
                400,
                "duplicate_book_identifier",
                f"Duplicate book identifier: {item!r}",
            )
        seen.add(item)


def canonical_signing_message(payload: QrPayload) -> bytes:
    """Canonical bytes a kiosk signs: all payload fields except ``signature``."""

    data = payload.model_dump(exclude={"signature"})
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def verify_qr_signature(payload: QrPayload, public_key: str) -> None:
    """Verify ``payload.signature`` with the kiosk's Ed25519 public key."""

    signature = _decode_key_material(payload.signature)
    key_bytes = _decode_key_material(public_key)

    try:
        Ed25519PublicKey.from_public_bytes(key_bytes).verify(
            signature, canonical_signing_message(payload)
        )
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise SelfCheckoutError(
            400,
            "invalid_qr_signature",
            "QR signature verification failed",
        ) from exc


def _decode_key_material(value: str) -> bytes:
    """Decode a standard or URL-safe base64 (padded or unpadded) Ed25519 key or signature."""

    value = value.strip()
    if not value:
        raise SelfCheckoutError(
            400,
            "invalid_qr_signature",
            "Missing signature or kiosk public key",
        )

    padded = value + "=" * (-len(value) % 4)
    try:
        if "-" in padded or "_" in padded:
            return base64.urlsafe_b64decode(padded)
        return base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SelfCheckoutError(
            400,
            "invalid_qr_signature",
            "Signature or kiosk public key is not valid base64",
        ) from exc
