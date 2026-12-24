from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field


class QrPayload(BaseModel):
    """The signed payload embedded in a kiosk-generated QR code.

    ``signature`` is an Ed25519 signature over the canonical JSON of every
    other field (sorted keys, compact separators), encoded as base64.
    The kiosk's public key is stored on the ``kiosks`` row, also base64.
    """

    model_config = ConfigDict(extra="forbid")

    version: int
    reader_id: str
    items: list[str] = Field(min_length=1)
    issued_at: int
    nonce: str
    signature: str


class SelfCheckoutSessionRequest(BaseModel):
    qr_payload: QrPayload


class SessionBookItem(BaseModel):
    external_id: str
    title: str | None = None
    authors: list[str] = Field(default_factory=list)


class LoanInformation(BaseModel):
    maximum_loans: int
    current_loans: int
    available_capacity: int


class SelfCheckoutSessionResponse(BaseModel):
    session_id: str
    status: str
    books: list[SessionBookItem]
    loan_information: LoanInformation
    created_at: datetime
    expires_at: datetime
