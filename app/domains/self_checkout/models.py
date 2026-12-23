from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Kiosk(Base):
    """A registered self-checkout kiosk and its Ed25519 public key."""

    __tablename__ = "kiosks"

    # Stable reader identifier embedded in the QR payload (e.g. "kiosk-01").
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    # Ed25519 public key encoded as base64 (padded or unpadded).
    public_key: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )


class ConsumedQrNonce(Base):
    """Single-use QR nonces consumed during self-checkout session creation."""

    __tablename__ = "consumed_qr_nonces"
    __table_args__ = (
        UniqueConstraint("reader_id", "nonce", name="uq_consumed_qr_nonces_reader_nonce"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reader_id: Mapped[str] = mapped_column(
        Text, ForeignKey("kiosks.id", ondelete="CASCADE"), nullable=False
    )
    nonce: Mapped[str] = mapped_column(Text, nullable=False)
    consumed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )


class SelfCheckoutSession(Base):
    """Temporary self-checkout session created after QR and eligibility checks."""

    __tablename__ = "self_checkout_sessions"

    session_id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.roll_no", ondelete="CASCADE"), nullable=False, index=True
    )
    kiosk_id: Mapped[str] = mapped_column(
        Text, ForeignKey("kiosks.id", ondelete="RESTRICT"), nullable=False
    )
    detected_barcodes: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False)
    initial_capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), default="PENDING", server_default="PENDING", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
