"""Self-checkout request verification, eligibility checks, and session creation."""

import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.domains.auth.errors import KohaSessionExpired
from app.domains.auth.koha_opac import get_patron_account
from app.domains.auth.service import reauthenticate
from app.domains.self_checkout.errors import SelfCheckoutError
from app.domains.self_checkout.item_store import SessionItemStore, session_item_store
from app.domains.self_checkout.models import ConsumedQrNonce, Kiosk, SelfCheckoutSession
from app.domains.self_checkout.qr import validate_qr_payload, verify_qr_signature
from app.domains.self_checkout.schemas import QrPayload
from app.domains.users.models import User

__all__ = [
    "create_self_checkout_session",
]


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def create_self_checkout_session(
    payload: QrPayload,
    user_id: str,
    db: AsyncSession,
    *,
    now: datetime | None = None,
    item_store: SessionItemStore = session_item_store,
) -> SelfCheckoutSession:
    """Verify QR payload, check user eligibility & capacity, consume nonce, and create session."""
    current_dt = _ensure_utc(now) if now is not None else datetime.now(timezone.utc)

    validate_qr_payload(payload, now=current_dt)

    kiosk = await _load_kiosk(db, payload.reader_id)
    verify_qr_signature(payload, kiosk.public_key)

    user = await _load_user(db, user_id)
    _assert_identity_is_eligible(user, now=current_dt)

    loan_count, loan_limit = await _fetch_loan_summary(user, db)
    available_capacity = loan_limit - loan_count
    if available_capacity <= 0:
        raise SelfCheckoutError(
            409,
            "maximum_checkout_limit_reached",
            "The patron has no remaining checkout capacity",
        )

    await _consume_nonce(db, payload.reader_id, payload.nonce, consumed_at=current_dt)

    session_id = secrets.token_urlsafe(32)
    expires_at = current_dt + timedelta(seconds=settings.SELF_CHECKOUT_SESSION_TTL_SECONDS)

    session_row = SelfCheckoutSession(
        session_id=session_id,
        user_id=user.roll_no,
        kiosk_id=kiosk.id,
        detected_barcodes=list(payload.items),
        initial_capacity=available_capacity,
        status="PENDING",
        created_at=current_dt,
        expires_at=expires_at,
    )
    db.add(session_row)
    await db.commit()

    item_store.store_items(
        session_id=session_id,
        barcodes=list(payload.items),
        created_at=current_dt,
        expires_at=expires_at,
    )

    return session_row


async def _load_kiosk(db: AsyncSession, reader_id: str) -> Kiosk:
    result = await db.execute(select(Kiosk).where(Kiosk.id == reader_id))
    kiosk = result.scalar_one_or_none()

    if kiosk is None:
        raise SelfCheckoutError(
            403, "unregistered_kiosk", "Kiosk is not registered"
        )
    if not kiosk.is_active:
        raise SelfCheckoutError(
            403, "inactive_kiosk", "Kiosk is inactive"
        )
    return kiosk


async def _load_user(db: AsyncSession, user_id: str) -> User:
    result = await db.execute(select(User).where(User.roll_no == user_id))
    user = result.scalar_one_or_none()

    if user is None:
        raise SelfCheckoutError(403, "invalid_user", "User account was not found")
    return user


def _assert_identity_is_eligible(user: User, *, now: datetime) -> None:
    if not user.cgisessid:
        raise SelfCheckoutError(
            403,
            "unlinked_koha_account",
            "User's Koha patron account is not linked or active",
        )

    if user.last_verified_at is None:
        raise SelfCheckoutError(
            401,
            "verification_expired",
            "User identity verification is missing or expired",
        )

    verification_age = now - _ensure_utc(user.last_verified_at)
    if verification_age > timedelta(days=settings.USER_VERIFICATION_TTL_DAYS):
        raise SelfCheckoutError(
            401,
            "verification_expired",
            "User identity verification has expired",
        )


async def _consume_nonce(
    db: AsyncSession,
    reader_id: str,
    nonce: str,
    *,
    consumed_at: datetime,
) -> None:
    stmt = (
        pg_insert(ConsumedQrNonce)
        .values(reader_id=reader_id, nonce=nonce, consumed_at=consumed_at)
        .on_conflict_do_nothing(
            index_elements=[ConsumedQrNonce.reader_id, ConsumedQrNonce.nonce]
        )
        .returning(ConsumedQrNonce.id)
    )
    result = await db.execute(stmt)
    if result.scalar_one_or_none() is None:
        raise SelfCheckoutError(
            409,
            "replayed_qr_payload",
            "QR payload has already been consumed",
        )


async def _fetch_loan_summary(
    user: User, db: AsyncSession
) -> tuple[int, int]:
    try:
        account = await get_patron_account(user.cgisessid, user.roll_no)
    except KohaSessionExpired:
        cgisessid = await reauthenticate(user, db)
        try:
            account = await get_patron_account(cgisessid, user.roll_no)
        except Exception as exc:
            raise SelfCheckoutError(
                502,
                "koha_unavailable",
                "Could not retrieve patron loan data from Koha",
            ) from exc
    except Exception as exc:
        raise SelfCheckoutError(
            502,
            "koha_unavailable",
            "Could not retrieve patron loan data from Koha",
        ) from exc

    if account.loan_limit <= 0 or account.loan_count < 0:
        raise SelfCheckoutError(
            502,
            "koha_unavailable",
            "Koha returned invalid patron loan data",
        )

    return account.loan_count, account.loan_limit
