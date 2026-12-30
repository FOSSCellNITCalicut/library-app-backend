"""Mapping Koha REST payloads into patron domain models."""

from app.domains.patrons.mapper import (
    build_charges_account,
    build_patron_account,
    loan_limit_for_roll_no,
    map_account_lines,
    map_checkout,
    map_holds,
    map_patron,
    map_pickup_locations,
)


def test_map_patron():
    assert map_patron(
        {"patron_id": "56", "firstname": "Adarsh", "surname": "P A", "email": "a@nitc.ac.in"}
    ) == ("Adarsh P A", "a@nitc.ac.in", 56)
    assert map_patron({"patron_id": 57}) == ("", None, 57)


def test_map_checkout_with_embedded_biblio():
    book = map_checkout(
        {
            "issue_id": 23,
            "date_due": "2026-12-31T23:59:00+00:00",
            "renewals_count": 1,
            "item": {
                "item_id": 100,
                "biblio_id": 897,
                "biblio": {"title": "Clean Code", "author": "Robert Martin"},
            },
        }
    )
    assert book.issue_id == 23
    assert book.biblio_id == 897
    assert book.title == "Clean Code"
    assert book.author == "Robert Martin"
    assert book.due_date == "2026-12-31T23:59:00+00:00"
    assert book.renewals_allowed == 0
    assert book.renewals_remaining == 0


def test_map_checkout_with_renewals():
    book = map_checkout(
        {
            "issue_id": 24,
            "date_due": "2026-12-31",
            "renewals_count": 1,
            "renewals_allowed": 3,
        }
    )
    assert book.renewals_allowed == 3
    assert book.renewals_remaining == 2


def test_map_account_lines():
    outstanding, history = map_account_lines(
        [
            {"type": "DEBIT", "amount": 25.5, "date": "2026-01-01"},
            {"type": "CREDIT", "amount": 5.25, "date": "2026-01-02"},
        ]
    )
    assert outstanding == 20.25
    assert [item.amount for item in history] == [25.5, -5.25]
    assert history[0].status == "DEBIT"


def test_map_account_lines_koha_balance_payload():
    outstanding, history = map_account_lines(
        {
            "balance": 15.0,
            "outstanding_debits": {
                "total": 15.0,
                "lines": [
                    {
                        "debit_type": "LOST",
                        "amount": 15.0,
                        "amount_outstanding": 15.0,
                        "date": "2026-12-22T15:37:38+00:00",
                        "description": "Lost item",
                    }
                ],
            },
            "outstanding_credits": {"total": 0, "lines": []},
        }
    )
    assert outstanding == 15.0
    assert [item.amount for item in history] == [15.0]
    assert history[0].status == "LOST"
    assert history[0].date == "2026-12-22T15:37:38+00:00"


def test_map_holds():
    holds = map_holds(
        [
            {
                "hold_id": 12,
                "biblio_id": 897,
                "status": "Waiting",
                "pickup_library_id": "MAIN",
                "pickup_library": {"name": "Central Library"},
                "biblio": {"title": "Clean Code"},
            }
        ]
    )
    assert len(holds) == 1
    assert holds[0].reserve_id == "12"
    assert holds[0].biblio_id == 897
    assert holds[0].title == "Clean Code"
    assert holds[0].branch == "Central Library"
    assert holds[0].status == "Waiting"


def test_map_pickup_locations():
    form = map_pickup_locations(
        [{"library_id": "MAIN", "name": "Central Library"}, {"library_id": "CSE", "name": "CSE"}]
    )
    assert form.holdable is True
    assert [branch.code for branch in form.branches] == ["MAIN", "CSE"]
    assert form.branches[0].is_default is True
    assert form.branches[1].is_default is False
    assert map_pickup_locations([]).holdable is False


def test_build_accounts():
    account = build_patron_account(
        {"patron_id": 56, "firstname": "Adarsh", "surname": "P A"},
        [{"issue_id": 23, "biblio_id": 897, "date_due": "2026-12-31"}],
        "B240119CS",
        patron_id=56,
    )
    assert account.name == "Adarsh P A"
    assert account.koha_patron_id == 56
    assert account.loan_count == 1
    assert account.loan_limit == 8
    assert account.checked_out_books[0].biblio_id == 897

    assert loan_limit_for_roll_no("M240119CS") == 10
    assert loan_limit_for_roll_no("FACULTY01") == 8

    charges = build_charges_account(
        [{"type": "DEBIT", "amount": 10, "date": "2026-01-01"}],
        "B240119CS",
        patron_id=56,
    )
    assert charges.outstanding_fine == 10
    assert charges.fine_history[0].amount == 10
