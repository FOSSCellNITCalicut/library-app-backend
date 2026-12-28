"""The public user service delegates account features to the Koha REST patron domain."""

import pytest

from app.domains.patrons import models as patron_models
from app.domains.users import service as users_service


@pytest.mark.asyncio
async def test_profile_and_charges_are_built_from_patron_rest_data(monkeypatch):
    account = patron_models.PatronAccount(
        name="Alex Student",
        email="alex@nitc.ac.in",
        koha_patron_id=56,
        loan_count=1,
        loan_limit=8,
        checked_out_books=[
            patron_models.CheckedOutBook(
                biblio_id=897,
                issue_id=23,
                title="Clean Code",
                author="Robert Martin",
                due_date="2027-01-01",
                renewals_allowed=3,
                renewals_remaining=2,
            )
        ],
    )
    charges = patron_models.PatronAccount(
        name="B240119CS",
        koha_patron_id=56,
        outstanding_fine=5.0,
        fine_history=[
            patron_models.FineHistoryItem(5.0, "2026-12-01", "DEBIT"),
            patron_models.FineHistoryItem(-2.0, "2026-12-02", "CREDIT"),
        ],
    )
    calls = []

    async def _get_patron_account(roll_no, db):
        calls.append(("account", roll_no, db))
        return account

    async def _get_charges(roll_no, db):
        calls.append(("charges", roll_no, db))
        return charges

    async def _no_account_cache(_roll_no):
        return None

    async def _no_charges_cache(_roll_no):
        return None

    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(users_service.patron_service, "get_patron_account", _get_patron_account)
    monkeypatch.setattr(users_service.patron_service, "get_charges", _get_charges)
    monkeypatch.setattr(users_service, "_get_account_cache", _no_account_cache)
    monkeypatch.setattr(users_service, "_get_charges_cache", _no_charges_cache)
    monkeypatch.setattr(users_service, "_store_account_cache", _noop)
    monkeypatch.setattr(users_service, "_store_charges_cache", _noop)

    db = object()
    profile = await users_service.get_user_profile("B240119CS", db)
    assert profile.roll_no == "B240119CS"
    assert profile.name == "Alex Student"
    assert profile.loan_summary.loan_count == 1
    assert profile.checked_out_books[0].issue_id == 23
    assert profile.checked_out_books[0].renewals_remaining == 2

    fines = await users_service.get_fines("B240119CS", db)
    history = await users_service.get_fines_history("B240119CS", db)
    activity = await users_service.get_account_activity("B240119CS", db)
    assert fines.outstanding_fine == 5.0
    assert [item.amount for item in history.items] == [5.0]
    assert [item.amount for item in activity.items] == [5.0, -2.0]
    assert calls == [
        ("account", "B240119CS", db),
        ("charges", "B240119CS", db),
        ("charges", "B240119CS", db),
        ("charges", "B240119CS", db),
    ]


@pytest.mark.asyncio
async def test_holds_and_mutations_delegate_to_patron_rest_domain(monkeypatch):
    calls = []

    async def _get_holds(roll_no, db):
        calls.append(("holds", roll_no, db))
        return [patron_models.HoldItem("12", 897, "Clean Code", "Central", "Waiting")]

    async def _place_hold(roll_no, biblio_id, branch_code, db):
        calls.append(("place", roll_no, biblio_id, branch_code, db))
        return True, "Hold placed successfully."

    async def _cancel_hold(roll_no, reserve_id, db):
        calls.append(("cancel", roll_no, reserve_id, db))
        return True, "Hold cancelled."

    async def _renew_checkout(roll_no, issue_id, db):
        calls.append(("renew", roll_no, issue_id, db))
        return True, "Book renewed successfully."

    async def _invalidate(roll_no):
        calls.append(("invalidate", roll_no))

    monkeypatch.setattr(users_service.patron_service, "get_holds", _get_holds)
    monkeypatch.setattr(users_service.patron_service, "place_hold", _place_hold)
    monkeypatch.setattr(users_service.patron_service, "cancel_hold", _cancel_hold)
    monkeypatch.setattr(users_service.patron_service, "renew_checkout", _renew_checkout)
    monkeypatch.setattr(users_service, "_invalidate_user_cache", _invalidate)

    db = object()
    holds = await users_service.get_holds("B240119CS", db)
    placed = await users_service.place_hold("B240119CS", 897, "MAIN", db)
    cancelled = await users_service.cancel_hold("B240119CS", "12", db)
    renewed = await users_service.renew_book("B240119CS", 23, db)

    assert holds.items[0].reserve_id == "12"
    assert placed.success is True
    assert cancelled.success is True
    assert renewed.success is True
    assert [call[0] for call in calls] == [
        "holds", "place", "invalidate", "cancel", "invalidate", "renew", "invalidate"
    ]
