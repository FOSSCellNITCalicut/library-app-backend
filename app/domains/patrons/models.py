"""Domain data shapes built from Koha REST patron responses."""

from dataclasses import dataclass, field


@dataclass
class CheckedOutBook:
    biblio_id: int
    title: str
    author: str
    due_date: str
    issue_id: int = 0
    renewals_allowed: int = 0
    renewals_remaining: int = 0


@dataclass
class FineHistoryItem:
    amount: float
    date: str
    status: str


@dataclass
class HoldItem:
    reserve_id: str
    biblio_id: int
    title: str = ""
    branch: str = ""
    status: str = ""


@dataclass
class PatronAccount:
    name: str
    email: str | None = None
    koha_patron_id: int | None = None
    loan_count: int = 0
    loan_limit: int = 0
    checked_out_books: list[CheckedOutBook] = field(default_factory=list)
    outstanding_fine: float = 0.0
    fine_history: list[FineHistoryItem] = field(default_factory=list)
    holds: list[HoldItem] = field(default_factory=list)

# Our librarian has agreed to implement the feature to place a hold on an item before pickup.

@dataclass
class PickupBranch:
    code: str
    name: str
    is_default: bool = False


@dataclass
class HoldFormData:
    branches: list[PickupBranch] = field(default_factory=list)
    holdable: bool = False
