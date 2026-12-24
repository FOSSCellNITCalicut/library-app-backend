from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field


class QrPayload(BaseModel):
    """The signed payload embedded in a kiosk-generated QR code.

    ``signature`` is an Ed25519 signature over the canonical JSON of every
    other field (sorted keys, compact separators), encoded as base64.
    The kiosk's public key is stored on the ``kiosks`` row, also base64.
    ``expires_at`` is the Unix timestamp after which the rotating kiosk has
    replaced this QR code and the server must reject it.
    """

    model_config = ConfigDict(extra="forbid")

    version: int
    reader_id: str
    items: list[str] = Field(min_length=1)
    issued_at: int
    expires_at: int
    nonce: str
    signature: str


class SelfCheckoutSessionRequest(BaseModel):
    qr_payload: QrPayload


class DetectedBookItem(BaseModel):
    barcode: str


class SelfCheckoutSessionResponse(BaseModel):
    session_id: str
    user_id: str
    kiosk_id: str
    status: str
    available_capacity: int
    detected_books: list[DetectedBookItem]
    created_at: datetime
    expires_at: datetime
