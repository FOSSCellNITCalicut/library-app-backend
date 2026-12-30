"""Patron resolution and Koha REST payload mapping."""

from typing import Any

from app.domains.patrons.models import (
    CheckedOutBook,
    FineHistoryItem,
    HoldFormData,
    HoldItem,
    PatronAccount,
    PickupBranch,
)


_LOAN_LIMIT_BY_ROLL_PREFIX = {
    "B": 8,
    "M": 10,
    "P": 10,
}
_DEFAULT_LOAN_LIMIT = 8


# Returns the borrowing limit for a roll number based on its category prefix (B/M/P), with a default fallback.
def loan_limit_for_roll_no(roll_no: str) -> int:
    prefix = roll_no[:1].upper() if roll_no else ""
    return _LOAN_LIMIT_BY_ROLL_PREFIX.get(prefix, _DEFAULT_LOAN_LIMIT)


# Safely coerces a value to int, returning default for None, bool, or invalid values.
def _as_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# Safely coerces a value to float, returning default for None, bool, or invalid values.
def _as_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# Safely coerces a value to a stripped string, returning default for None or blank values.
def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip() or default


# Extracts display name, email, and Koha patron_id from a patron REST record.
def map_patron(patron: dict) -> tuple[str, str | None, int | None]:
    first_name = _as_str(patron.get("firstname"))
    surname = _as_str(patron.get("surname"))
    name = " ".join(part for part in (first_name, surname) if part)
    email = _as_str(patron.get("email")) or None
    patron_id = _as_int(patron.get("patron_id")) or None
    return name, email, patron_id


# Maps a single Koha checkout record (with optional embedded item/biblio) to a CheckedOutBook.
def map_checkout(checkout: dict) -> CheckedOutBook:
    item = checkout.get("item") if isinstance(checkout.get("item"), dict) else {}
    nested_biblio = item.get("biblio") if isinstance(item.get("biblio"), dict) else {}
    biblio = nested_biblio or (checkout.get("biblio") if isinstance(checkout.get("biblio"), dict) else {})

    biblio_id = _as_int(
        checkout.get("biblio_id")
        or item.get("biblio_id")
        or biblio.get("biblio_id")
        or checkout.get("biblionumber")
    )
    title = _as_str(biblio.get("title") or item.get("title") or checkout.get("title"))
    author = _as_str(biblio.get("author") or checkout.get("author"))
    if not author and isinstance(biblio.get("authors"), list) and biblio["authors"]:
        author = _as_str(biblio["authors"][0])

    renewals_allowed = _as_int(
        checkout.get("renewals_allowed")
        or biblio.get("renewals_allowed")
        or item.get("renewals_allowed")
    )
    raw_renewals = checkout.get("renewals")
    renewals_count = _as_int(
        checkout.get("renewals_count"),
        default=len(raw_renewals) if isinstance(raw_renewals, list) else 0,
    )
    renewals_remaining = _as_int(
        checkout.get("renewals_remaining"),
        default=max(renewals_allowed - renewals_count, 0),
    )

    return CheckedOutBook(
        biblio_id=biblio_id,
        title=title,
        author=author,
        due_date=_as_str(checkout.get("date_due") or checkout.get("due_date")),
        issue_id=_as_int(checkout.get("issue_id")),
        renewals_allowed=renewals_allowed,
        renewals_remaining=renewals_remaining,
    )


# Maps a list of Koha checkout records to CheckedOutBook objects, skipping non-dict entries.
def map_checkouts(checkouts: list[dict]) -> list[CheckedOutBook]:
    return [map_checkout(checkout) for checkout in checkouts if isinstance(checkout, dict)]


# Converts Koha account lines to (outstanding_balance, fine/credit history), treating credits as negative amounts.
def _outstanding_lines(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [line for line in payload if isinstance(line, dict)]
    if not isinstance(payload, dict):
        return []

    lines: list[dict] = []
    for section, kind in (
        ("outstanding_debits", "DEBIT"),
        ("outstanding_credits", "CREDIT"),
    ):
        group = payload.get(section)
        raw_lines = group.get("lines", []) if isinstance(group, dict) else []
        for line in raw_lines:
            if not isinstance(line, dict):
                continue
            normalized = dict(line)
            line_type = normalized.get("type") or (
                line.get("debit_type") if kind == "DEBIT" else None
            )
            normalized["type"] = "CREDIT" if kind == "CREDIT" else (
                _as_str(line_type) or kind
            )
            if line.get("amount_outstanding") is not None:
                normalized["amount"] = line["amount_outstanding"]
            lines.append(normalized)
    return lines


def map_account_lines(lines: Any) -> tuple[float, list[FineHistoryItem]]:
    has_balance = isinstance(lines, dict) and lines.get("balance") is not None
    outstanding = _as_float(lines.get("balance")) if has_balance else 0.0
    history: list[FineHistoryItem] = []

    for line in _outstanding_lines(lines):
        line_type = _as_str(line.get("type")).upper()
        amount = abs(_as_float(line.get("amount")))
        signed_amount = -amount if line_type == "CREDIT" else amount
        if not has_balance:
            outstanding += signed_amount
        history.append(
            FineHistoryItem(
                amount=signed_amount,
                date=_as_str(line.get("date")),
                status=line_type or _as_str(line.get("description")),
            )
        )

    return round(outstanding, 2), history


# Maps a single Koha hold record to a HoldItem, resolving embedded biblio and pickup-library details.
def map_hold(hold: dict) -> HoldItem:
    pickup_library = hold.get("pickup_library") if isinstance(hold.get("pickup_library"), dict) else {}
    biblio = hold.get("biblio") if isinstance(hold.get("biblio"), dict) else {}
    return HoldItem(
        reserve_id=_as_str(hold.get("hold_id") or hold.get("reserve_id")),
        biblio_id=_as_int(hold.get("biblio_id") or biblio.get("biblio_id")),
        title=_as_str(biblio.get("title") or hold.get("title")),
        branch=_as_str(pickup_library.get("name") or hold.get("pickup_library_id")),
        status=_as_str(hold.get("status")),
    )


# Maps a list of Koha hold records to HoldItem objects, skipping non-dict entries.
def map_holds(holds: list[dict]) -> list[HoldItem]:
    return [map_hold(hold) for hold in holds if isinstance(hold, dict)]


# Normalizes pickup-locations payloads (list or wrapped dict) into HoldFormData with branch defaults.
def map_pickup_locations(payload: Any) -> HoldFormData:
    if isinstance(payload, dict):
        raw_locations = payload.get("pickup_locations") or payload.get("libraries") or []
    elif isinstance(payload, list):
        raw_locations = payload
    else:
        raw_locations = []

    has_explicit_default = any(
        isinstance(location, dict) and bool(location.get("is_default"))
        for location in raw_locations
    )

    branches: list[PickupBranch] = []
    for index, location in enumerate(raw_locations):
        if not isinstance(location, dict):
            continue
        code = _as_str(location.get("library_id") or location.get("code"))
        if not code:
            continue
        branches.append(
            PickupBranch(
                code=code,
                name=_as_str(location.get("name"), default=code),
                is_default=bool(location.get("is_default"))
                or (not has_explicit_default and index == 0),
            )
        )

    return HoldFormData(branches=branches, holdable=bool(branches))


# Builds a PatronAccount profile from patron details and active checkouts for the given user.
def build_patron_account(
    patron: dict,
    checkouts: list[dict],
    roll_no: str,
    *,
    patron_id: int | None = None,
) -> PatronAccount:
    name, email, resolved_id = map_patron(patron)
    books = map_checkouts(checkouts)
    return PatronAccount(
        name=name or roll_no,
        email=email,
        koha_patron_id=patron_id or resolved_id,
        loan_count=len(books),
        loan_limit=loan_limit_for_roll_no(roll_no),
        checked_out_books=books,
    )


# Builds a PatronAccount containing outstanding balance and charge history for the given user.
def build_charges_account(
    lines: Any,
    roll_no: str,
    *,
    patron_id: int | None = None,
) -> PatronAccount:
    outstanding, history = map_account_lines(lines)
    return PatronAccount(
        name=roll_no,
        koha_patron_id=patron_id,
        outstanding_fine=outstanding,
        fine_history=history,
    )
