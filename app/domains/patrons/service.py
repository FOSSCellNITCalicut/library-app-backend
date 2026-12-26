"""Koha REST-backed patron services scoped to the authenticated app user."""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domains.patrons.errors import AmbiguousPatronError, PatronMismatchError, PatronNotFoundError
from app.domains.patrons.mapper import (
    build_charges_account,
    build_patron_account,
    map_checkouts,
    map_holds,
    map_pickup_locations,
)
from app.domains.patrons.models import HoldFormData, HoldItem, PatronAccount
from app.domains.users.models import User
from app.integrations.koha.client import KohaClient, koha_client
from app.integrations.koha.errors import KohaConflictError, KohaNotFoundError, KohaPermissionError


_RENEWAL_ERROR_MESSAGES = {
    "too_many": "You've used all your renewals for this item.",
    "too_many_renewals": "You've used all your renewals for this item.",
    "too_many_renewals_for_patron": "You've reached the maximum number of renewals allowed.",
    "on_reserve": "This item can't be renewed because it's on hold for another patron.",
    "cannot_renew_item_reserves": "This item can't be renewed because it's on hold for another patron.",
    "too_soon": "This item cannot be renewed yet.",
    "no_checkout": "This item doesn't appear to be checked out to you.",
}


# Returns the provided KohaClient or falls back to the shared singleton client.
def _resolve_client(client: KohaClient | None) -> KohaClient:
    return client or koha_client


# Resolves the authenticated user's roll_no to a Koha patron_id, looking up and persisting it when missing.
async def resolve_patron(
    roll_no: str,
    db: AsyncSession,
    *,
    client: KohaClient | None = None,
) -> int:
    result = await db.execute(select(User).where(User.roll_no == roll_no))
    user = result.scalar_one_or_none()
    if user is None:
        
        raise PatronNotFoundError()

    if user.koha_patron_id is not None:
        return int(user.koha_patron_id)

    koha = _resolve_client(client)
    matches = await koha.get_patron_by_userid(roll_no)
    if len(matches) != 1:
        if not matches:
            raise PatronNotFoundError()
        raise AmbiguousPatronError()

    patron_id = matches[0].get("patron_id") if isinstance(matches[0], dict) else None
    try:
        resolved_id = int(patron_id)
    except (TypeError, ValueError) as exc:
        raise PatronNotFoundError() from exc

    user.koha_patron_id = resolved_id
    await db.commit()
    return resolved_id


# Fetches a patron's profile and active checkouts from Koha and returns a PatronAccount.
async def get_patron_account(
    roll_no: str,
    db: AsyncSession,
    *,
    client: KohaClient | None = None,
) -> PatronAccount:
    koha = _resolve_client(client)
    patron_id = await resolve_patron(roll_no, db, client=koha)
    patron, checkouts = await asyncio.gather(
        koha.get_patron(patron_id),
        koha.get_patron_checkouts(patron_id),
    )
    return build_patron_account(patron, checkouts, roll_no, patron_id=patron_id)


# Fetches a patron's account lines from Koha and returns balances/history as a PatronAccount.
async def get_charges(
    roll_no: str,
    db: AsyncSession,
    *,
    client: KohaClient | None = None,
) -> PatronAccount:
    koha = _resolve_client(client)
    patron_id = await resolve_patron(roll_no, db, client=koha)
    lines = await koha.get_patron_account(patron_id)
    return build_charges_account(lines, roll_no, patron_id=patron_id)


# Fetches a patron's active holds from Koha and maps them to HoldItem objects.
async def get_holds(
    roll_no: str,
    db: AsyncSession,
    *,
    client: KohaClient | None = None,
) -> list[HoldItem]:
    koha = _resolve_client(client)
    patron_id = await resolve_patron(roll_no, db, client=koha)
    return map_holds(await koha.get_patron_holds(patron_id, old=False))


# Fetches pickup locations for a biblio and returns holdability/pickup-branch data.
async def get_hold_form(
    biblio_id: int,
    *,
    client: KohaClient | None = None,
) -> HoldFormData:
    koha = _resolve_client(client)
    return map_pickup_locations(await koha.get_pickup_locations(biblio_id))


# Places a hold for the authenticated patron after validating pickup location and duplicate holds.
async def place_hold(
    roll_no: str,
    biblio_id: int,
    branch_code: str,
    db: AsyncSession,
    *,
    client: KohaClient | None = None,
) -> tuple[bool, str]:
    koha = _resolve_client(client)
    patron_id = await resolve_patron(roll_no, db, client=koha)

    form = await get_hold_form(biblio_id, client=koha)
    if not form.holdable:
        return False, "This item is not currently available for holds."

    valid_codes = {branch.code for branch in form.branches}
    pickup_library_id = branch_code if branch_code in valid_codes else next(
        (branch.code for branch in form.branches if branch.is_default), None
    )
    if pickup_library_id is None:
        return False, "No pickup location is available for this item."

    if any(hold.biblio_id == biblio_id for hold in await get_holds(roll_no, db, client=koha)):
        return False, "You already have an active hold on this item."

    try:
        await koha.place_hold(
            {
                "patron_id": patron_id,
                "biblio_id": biblio_id,
                "pickup_library_id": pickup_library_id,
            }
        )
    except KohaPermissionError:
        return False, "You are not permitted to place this hold."
    except KohaConflictError:
        return False, (
            "Hold request was declined. You may already have a hold on this item, "
            "or you have reached the maximum number of holds allowed."
        )
    except KohaNotFoundError:
        return False, "This item is not available for holds."

    return True, "Hold placed successfully."


# Cancels a patron-owned hold, rejecting requests for holds not belonging to the authenticated patron.
async def cancel_hold(
    roll_no: str,
    reserve_id: str,
    db: AsyncSession,
    *,
    client: KohaClient | None = None,
) -> tuple[bool, str]:
    koha = _resolve_client(client)
    await resolve_patron(roll_no, db, client=koha)

    holds = await get_holds(roll_no, db, client=koha)
    match = next((hold for hold in holds if hold.reserve_id == str(reserve_id)), None)
    if match is None:
        raise PatronMismatchError()

    try:
        await koha.cancel_hold(int(match.reserve_id))
    except KohaNotFoundError:
        return False, "Could not find that hold. It may already be cancelled."
    except KohaPermissionError:
        return False, "You are not permitted to cancel this hold."

    return True, "Hold cancelled."


# Renews a patron-owned checkout, mapping Koha renewal errors to user-facing messages.
async def renew_checkout(
    roll_no: str,
    issue_id: int,
    db: AsyncSession,
    *,
    client: KohaClient | None = None,
) -> tuple[bool, str]:
    koha = _resolve_client(client)
    patron_id = await resolve_patron(roll_no, db, client=koha)

    checkouts = map_checkouts(await koha.get_patron_checkouts(patron_id))
    if not any(checkout.issue_id == issue_id for checkout in checkouts):
        raise PatronMismatchError()

    try:
        await koha.renew_checkout(issue_id)
    except KohaPermissionError as exc:
        return False, _RENEWAL_ERROR_MESSAGES.get(
            exc.error_code or "", "Renewal was declined by the library."
        )
    except KohaNotFoundError:
        return False, "This item doesn't appear to be checked out to you."

    return True, "Book renewed successfully."
