"""Koha REST patron service behaviour with a mocked KohaClient."""

import asyncio
from types import SimpleNamespace

import pytest

from app.domains.patrons import service
from app.domains.patrons.errors import AmbiguousPatronError, PatronMismatchError, PatronNotFoundError
from app.integrations.koha.errors import KohaConflictError, KohaNotFoundError, KohaPermissionError


def _run(coro):
    return asyncio.run(coro)


class FakeResult:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user


class FakeDb:
    def __init__(self, user=None):
        self.user = user
        self.commits = 0

    async def execute(self, _stmt):
        return FakeResult(self.user)

    async def commit(self):
        self.commits += 1


class FakeKoha:
    def __init__(
        self,
        *,
        patron_lookup=None,
        patron=None,
        checkouts=None,
        account=None,
        holds=None,
        pickup_locations=None,
        place_hold_error=None,
        cancel_hold_error=None,
        renew_error=None,
    ):
        self.patron_lookup = patron_lookup if patron_lookup is not None else [{"patron_id": 56}]
        self.patron = patron or {"patron_id": 56, "firstname": "Adarsh", "surname": "P A"}
        self.checkouts = checkouts if checkouts is not None else [
            {"issue_id": 23, "date_due": "2026-12-31", "item": {"biblio_id": 897, "biblio": {"title": "Clean Code"}}}
        ]
        self.account = account if account is not None else {
            "balance": 12.5,
            "outstanding_debits": {
                "total": 12.5,
                "lines": [
                    {
                        "debit_type": "OVERDUE",
                        "amount": 12.5,
                        "amount_outstanding": 12.5,
                        "date": "2026-01-01",
                        "description": "Overdue fine",
                    }
                ],
            },
            "outstanding_credits": {"total": 0, "lines": []},
        }
        self.holds = holds if holds is not None else [
            {"hold_id": 12, "biblio_id": 700, "status": "Waiting", "pickup_library": {"name": "Central"}}
        ]
        self.pickup_locations = pickup_locations if pickup_locations is not None else [
            {"library_id": "MAIN", "name": "Central"},
            {"library_id": "CSE", "name": "CSE"},
        ]
        self.place_hold_error = place_hold_error
        self.cancel_hold_error = cancel_hold_error
        self.renew_error = renew_error
        self.calls: list[tuple] = []

    async def get_patron_by_userid(self, userid):
        self.calls.append(("get_patron_by_userid", userid))
        return self.patron_lookup

    async def get_patron(self, patron_id):
        self.calls.append(("get_patron", patron_id))
        return self.patron

    async def get_patron_checkouts(self, patron_id):
        self.calls.append(("get_patron_checkouts", patron_id))
        return self.checkouts

    async def get_patron_account(self, patron_id):
        self.calls.append(("get_patron_account", patron_id))
        return self.account

    async def get_patron_holds(self, patron_id, *, old=False):
        self.calls.append(("get_patron_holds", patron_id, old))
        return self.holds

    async def get_pickup_locations(self, biblio_id):
        self.calls.append(("get_pickup_locations", biblio_id))
        return self.pickup_locations

    async def place_hold(self, payload):
        self.calls.append(("place_hold", payload))
        if self.place_hold_error:
            raise self.place_hold_error
        return {"hold_id": 99}

    async def cancel_hold(self, hold_id):
        self.calls.append(("cancel_hold", hold_id))
        if self.cancel_hold_error:
            raise self.cancel_hold_error

    async def renew_checkout(self, checkout_id):
        self.calls.append(("renew_checkout", checkout_id))
        if self.renew_error:
            raise self.renew_error
        return {"issue_id": checkout_id}


def _user(patron_id=None):
    return SimpleNamespace(roll_no="B240119CS", koha_patron_id=patron_id)


def test_resolve_patron_looks_up_and_persists_id():
    user = _user()
    db = FakeDb(user)
    koha = FakeKoha()
    assert _run(service.resolve_patron("B240119CS", db, client=koha)) == 56
    assert user.koha_patron_id == 56
    assert db.commits == 1
    assert koha.calls == [("get_patron_by_userid", "B240119CS")]


def test_resolve_patron_uses_persisted_id_without_lookup():
    db = FakeDb(_user(patron_id=56))
    koha = FakeKoha()
    assert _run(service.resolve_patron("B240119CS", db, client=koha)) == 56
    assert koha.calls == []
    assert db.commits == 0


def test_resolve_patron_rejects_missing_or_ambiguous_match():
    with pytest.raises(PatronNotFoundError):
        _run(service.resolve_patron("B240119CS", FakeDb(None), client=FakeKoha()))

    with pytest.raises(PatronNotFoundError):
        _run(service.resolve_patron("B240119CS", FakeDb(_user()), client=FakeKoha(patron_lookup=[])))

    with pytest.raises(AmbiguousPatronError):
        _run(service.resolve_patron(
            "B240119CS",
            FakeDb(_user()),
            client=FakeKoha(patron_lookup=[{"patron_id": 1}, {"patron_id": 2}]),
        ))


def test_get_patron_account_and_charges():
    db = FakeDb(_user(patron_id=56))
    koha = FakeKoha()
    account = _run(service.get_patron_account("B240119CS", db, client=koha))
    assert account.name == "Adarsh P A"
    assert account.koha_patron_id == 56
    assert account.loan_count == 1
    assert account.loan_limit == 8
    assert account.checked_out_books[0].issue_id == 23

    charges = _run(service.get_charges("B240119CS", db, client=koha))
    assert charges.outstanding_fine == 12.5
    assert ("get_patron_account", 56) in koha.calls


def test_get_holds_and_hold_form():
    db = FakeDb(_user(patron_id=56))
    koha = FakeKoha()
    holds = _run(service.get_holds("B240119CS", db, client=koha))
    assert [h.reserve_id for h in holds] == ["12"]
    assert ("get_patron_holds", 56, False) in koha.calls

    form = _run(service.get_hold_form(897, client=koha))
    assert form.holdable is True
    assert [b.code for b in form.branches] == ["MAIN", "CSE"]


def test_place_hold_success_and_validation():
    db = FakeDb(_user(patron_id=56))
    koha = FakeKoha()
    ok, _message = _run(service.place_hold("B240119CS", 897, "MAIN", db, client=koha))
    assert ok is True
    assert ("place_hold", {"patron_id": 56, "biblio_id": 897, "pickup_library_id": "MAIN"}) in koha.calls

    ok, message = _run(service.place_hold("B240119CS", 897, "MAIN", db, client=FakeKoha(pickup_locations=[])))
    assert ok is False
    assert "not currently available" in message

    ok, message = _run(
        service.place_hold("B240119CS", 897, "MAIN", db, client=FakeKoha(holds=[{"hold_id": 12, "biblio_id": 897}]))
    )
    assert ok is False
    assert "already have an active hold" in message


def test_place_hold_maps_koha_errors():
    db = FakeDb(_user(patron_id=56))
    ok, _ = _run(service.place_hold(
        "B240119CS", 897, "MAIN", db,
        client=FakeKoha(place_hold_error=KohaPermissionError("denied", status_code=403)),
    ))
    assert ok is False

    ok, message = _run(service.place_hold(
        "B240119CS", 897, "MAIN", db,
        client=FakeKoha(place_hold_error=KohaConflictError("conflict", status_code=409)),
    ))
    assert ok is False
    assert "declined" in message


def test_cancel_hold_enforces_patron_ownership():
    db = FakeDb(_user(patron_id=56))
    with pytest.raises(PatronMismatchError):
        _run(service.cancel_hold("B240119CS", "999", db, client=FakeKoha()))

    koha = FakeKoha()
    ok, _message = _run(service.cancel_hold("B240119CS", "12", db, client=koha))
    assert ok is True
    assert ("cancel_hold", 12) in koha.calls

    ok, message = _run(service.cancel_hold(
        "B240119CS", "12", db,
        client=FakeKoha(cancel_hold_error=KohaNotFoundError("missing", status_code=404)),
    ))
    assert ok is False
    assert "already be cancelled" in message


def test_renew_checkout_enforces_ownership_and_maps_errors():
    db = FakeDb(_user(patron_id=56))
    with pytest.raises(PatronMismatchError):
        _run(service.renew_checkout("B240119CS", 24, db, client=FakeKoha()))

    koha = FakeKoha()
    ok, _ = _run(service.renew_checkout("B240119CS", 23, db, client=koha))
    assert ok is True
    assert ("renew_checkout", 23) in koha.calls

    ok, message = _run(service.renew_checkout(
        "B240119CS", 23, db,
        client=FakeKoha(renew_error=KohaPermissionError("denied", status_code=403, error_code="on_reserve")),
    ))
    assert ok is False
    assert "on hold for another patron" in message
