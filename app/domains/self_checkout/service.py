"""Self-checkout request verification, eligibility checks, and session creation."""

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.domains.auth.errors import KohaSessionExpired
from app.domains.auth.koha_opac import get_patron_account
from app.domains.auth.service import reauthenticate
from app.domains.books.models import Book, BookCopy
from app.domains.self_checkout.errors import SelfCheckoutError
from app.domains.self_checkout.item_store import SessionItemStore, session_item_store
from app.domains.self_checkout.models import Kiosk, SelfCheckoutSession
from app.domains.self_checkout.nonce_store import NonceStore, nonce_store
from app.domains.self_checkout.qr import validate_qr_payload, verify_qr_signature
from app.domains.self_checkout.schemas import QrPayload, SessionBookItem
from app.domains.users.models import User

__all__ = [
    "CreatedSelfCheckoutSession",
    "create_self_checkout_session",
]


@dataclass(frozen=True)
class CreatedSelfCheckoutSession:
    session: SelfCheckoutSession
    books: list[SessionBookItem]
    maximum_loans: int
    current_loans: int
    available_capacity: int


async def create_self_checkout_session(
    payload: QrPayload,
    user_id: str,
    db: AsyncSession,
    *,
    now: datetime | None = None,
    item_store: SessionItemStore = session_item_store,
    nonces: NonceStore = nonce_store,
) -> CreatedSelfCheckoutSession:
    """Verify QR payload, check user eligibility & capacity, consume nonce, and create session."""
    current_dt = now or datetime.now(timezone.utc)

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

    await nonces.consume(payload.reader_id, payload.nonce)

    books = await _resolve_book_metadata(db, payload.items)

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

    return CreatedSelfCheckoutSession(
        session=session_row,
        books=books,
        maximum_loans=loan_limit,
        current_loans=loan_count,
        available_capacity=available_capacity,
    )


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

    if now - user.last_verified_at > timedelta(days=settings.USER_VERIFICATION_TTL_DAYS):
        raise SelfCheckoutError(
            401,
            "verification_expired",
            "User identity verification has expired",
        )


async def _resolve_book_metadata(
    db: AsyncSession, external_ids: list[str]
) -> list[SessionBookItem]:
    result = await db.execute(
        select(BookCopy.external_id, Book.title, Book.authors)
        .join(Book, BookCopy.biblio_id == Book.biblio_id)
        .where(BookCopy.external_id.in_(external_ids))
    )
    by_ext_id: dict[str, tuple[str | None, list[str]]] = {}
    for ext_id, title, authors in result.all():
        if ext_id is not None and ext_id not in by_ext_id:
            by_ext_id[ext_id] = (title, list(authors or []))

    return [
        SessionBookItem(
            external_id=ext_id,
            title=by_ext_id.get(ext_id, (None, []))[0],
            authors=by_ext_id.get(ext_id, (None, []))[1],
        )
        for ext_id in external_ids
    ]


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
