import dataclasses
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as _cache
from app.domains.patrons import service as patron_service
from app.domains.patrons.models import (
    CheckedOutBook as PatronCheckedOutBook,
    FineHistoryItem as PatronFineHistoryItem,
    HoldItem as PatronHoldItem,
    PatronAccount,
)
from app.domains.users.schemas import (
    AccountActivityResponse,
    BookStatusResponse,
    CancelHoldResponse,
    CheckedOutBook,
    FineHistoryResponse,
    FineHistoryItem,
    FinesResponse,
    HoldFormResponse,
    HoldItem,
    HoldsResponse,
    LoanSummary,
    PickupBranch,
    PlaceHoldResponse,
    RenewBookResponse,
    UserMeResponse,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Cache serialization helpers
# ---------------------------------------------------------------------------

def _account_to_dict(account: PatronAccount) -> dict:
    return dataclasses.asdict(account)


def _dict_to_account(data: dict) -> PatronAccount:
    return PatronAccount(
        name=data["name"],
        email=data.get("email"),
        koha_patron_id=data.get("koha_patron_id"),
        loan_count=data.get("loan_count", 0),
        loan_limit=data.get("loan_limit", 0),
        checked_out_books=[
            PatronCheckedOutBook(**book)
            for book in data.get("checked_out_books", [])
        ],
        outstanding_fine=data.get("outstanding_fine", 0.0),
        fine_history=[
            PatronFineHistoryItem(**item)
            for item in data.get("fine_history", [])
        ],
        holds=[PatronHoldItem(**hold) for hold in data.get("holds", [])],
    )


async def _store_account_cache(roll_no: str, account: PatronAccount) -> None:
    await _cache.set_json(
        _cache.account_key(roll_no), _account_to_dict(account), _cache.ACCOUNT_TTL
    )
    biblio_ids = [str(book.biblio_id) for book in account.checked_out_books]
    if biblio_ids:
        await _cache.sadd_with_ttl(
            _cache.borrowed_set_key(roll_no), biblio_ids, _cache.ACCOUNT_TTL
        )
    else:
        # No books checked out -- remove stale entries so the negative fast
        # path agrees with the account cache.
        await _cache.delete(_cache.borrowed_set_key(roll_no))


async def _get_account_cache(roll_no: str) -> PatronAccount | None:
    data = await _cache.get_json(_cache.account_key(roll_no))
    if data is None:
        return None
    try:
        return _dict_to_account(data)
    except Exception as exc:
        logger.warning("Corrupt account cache; discarding (error_type=%s)", type(exc).__name__)
        return None


async def _store_charges_cache(roll_no: str, account: PatronAccount) -> None:
    await _cache.set_json(
        _cache.charges_key(roll_no), _account_to_dict(account), _cache.CHARGES_TTL
    )


async def _get_charges_cache(roll_no: str) -> PatronAccount | None:
    data = await _cache.get_json(_cache.charges_key(roll_no))
    if data is None:
        return None
    try:
        return _dict_to_account(data)
    except Exception as exc:
        logger.warning("Corrupt charges cache; discarding (error_type=%s)", type(exc).__name__)
        return None


async def _invalidate_user_cache(roll_no: str) -> None:
    await _cache.delete(
        _cache.account_key(roll_no),
        _cache.charges_key(roll_no),
        _cache.borrowed_set_key(roll_no),
    )


async def _get_account(roll_no: str, db: AsyncSession) -> PatronAccount:
    cached = await _get_account_cache(roll_no)
    if cached is not None:
        return cached
    account = await patron_service.get_patron_account(roll_no, db)
    await _store_account_cache(roll_no, account)
    return account


async def _get_charges(roll_no: str, db: AsyncSession) -> PatronAccount:
    cached = await _get_charges_cache(roll_no)
    if cached is not None:
        return cached
    account = await patron_service.get_charges(roll_no, db)
    await _store_charges_cache(roll_no, account)
    return account


# ---------------------------------------------------------------------------
# Response builders
# ---------------------------------------------------------------------------

def _build_user_me_response(roll_no: str, account: PatronAccount) -> UserMeResponse:
    return UserMeResponse(
        roll_no=roll_no,
        name=account.name,
        email=account.email,
        loan_summary=LoanSummary(
            loan_count=account.loan_count,
            loan_limit=account.loan_limit,
        ),
        checked_out_books=[
            CheckedOutBook(
                biblio_id=book.biblio_id,
                issue_id=book.issue_id,
                title=book.title,
                author=book.author,
                due_date=book.due_date,
                renewals_allowed=book.renewals_allowed,
                renewals_remaining=book.renewals_remaining,
            )
            for book in account.checked_out_books
        ],
    )


def _build_book_status(account: PatronAccount, biblio_id: int) -> BookStatusResponse:
    match = next(
        (book for book in account.checked_out_books if book.biblio_id == biblio_id),
        None,
    )
    if match is None:
        return BookStatusResponse(borrowed_by_current_user=False)
    return BookStatusResponse(
        borrowed_by_current_user=True,
        issue_id=match.issue_id,
        renewals_allowed=match.renewals_allowed,
        renewals_remaining=match.renewals_remaining,
    )


# ---------------------------------------------------------------------------
# Service functions
# ---------------------------------------------------------------------------

async def get_user_profile(roll_no: str, db: AsyncSession) -> UserMeResponse:
    return _build_user_me_response(roll_no, await _get_account(roll_no, db))


async def get_fines(roll_no: str, db: AsyncSession) -> FinesResponse:
    account = await _get_charges(roll_no, db)
    return FinesResponse(outstanding_fine=account.outstanding_fine)


async def get_fines_history(roll_no: str, db: AsyncSession) -> FineHistoryResponse:
    account = await _get_charges(roll_no, db)
    return FineHistoryResponse(
        items=[
            FineHistoryItem(amount=item.amount, date=item.date, status=item.status)
            for item in account.fine_history
            if item.amount > 0
        ]
    )


async def get_account_activity(roll_no: str, db: AsyncSession) -> AccountActivityResponse:
    account = await _get_charges(roll_no, db)
    return AccountActivityResponse(
        items=[
            FineHistoryItem(amount=item.amount, date=item.date, status=item.status)
            for item in account.fine_history
        ]
    )


async def get_book_status(
    roll_no: str, biblio_id: int, db: AsyncSession
) -> BookStatusResponse:
    # A negative Redis-set hit avoids deserializing the account cache for the
    # common case where the patron has not borrowed this title.
    in_set = await _cache.sismember(_cache.borrowed_set_key(roll_no), str(biblio_id))
    if in_set is False:
        return BookStatusResponse(borrowed_by_current_user=False)
    return _build_book_status(await _get_account(roll_no, db), biblio_id)


async def get_hold_form(
    roll_no: str, biblio_id: int, db: AsyncSession
) -> HoldFormResponse:
    # The route remains authenticated; pickup availability itself is a
    # bibliographic query and has no patron identifier in the Koha endpoint.
    del roll_no, db
    form = await patron_service.get_hold_form(biblio_id)
    return HoldFormResponse(
        biblio_id=biblio_id,
        holdable=form.holdable,
        branches=[
            PickupBranch(code=branch.code, name=branch.name, is_default=branch.is_default)
            for branch in form.branches
        ],
    )


async def place_hold(
    roll_no: str, biblio_id: int, branch_code: str, db: AsyncSession
) -> PlaceHoldResponse:
    success, message = await patron_service.place_hold(
        roll_no, biblio_id, branch_code, db
    )
    if success:
        await _invalidate_user_cache(roll_no)
    return PlaceHoldResponse(success=success, message=message)


async def get_holds(roll_no: str, db: AsyncSession) -> HoldsResponse:
    holds = await patron_service.get_holds(roll_no, db)
    return HoldsResponse(
        items=[
            HoldItem(
                reserve_id=hold.reserve_id,
                biblio_id=hold.biblio_id,
                title=hold.title,
                branch=hold.branch,
                status=hold.status,
            )
            for hold in holds
        ]
    )


async def renew_book(roll_no: str, issue_id: int, db: AsyncSession) -> RenewBookResponse:
    success, message = await patron_service.renew_checkout(roll_no, issue_id, db)
    if success:
        await _invalidate_user_cache(roll_no)
    return RenewBookResponse(success=success, message=message)


async def cancel_hold(
    roll_no: str, reserve_id: str, db: AsyncSession
) -> CancelHoldResponse:
    success, message = await patron_service.cancel_hold(roll_no, reserve_id, db)
    if success:
        await _invalidate_user_cache(roll_no)
    return CancelHoldResponse(success=success, message=message)
