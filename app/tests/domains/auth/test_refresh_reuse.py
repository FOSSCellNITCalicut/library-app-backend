# Refresh-token rotation and reuse detection.
#
# The bug these tests pin down: reuse detection used to `db.delete(user)`,
# wiping the whole account and, with a second stale client, causing an
# infinite login -> 401 -> refresh -> delete loop. The user row must survive
# every path, and only a genuine replay of the just-rotated token may revoke
# the session.

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.domains.auth import service


def _refresh_token(jti):
    return service.create_refresh_token("B23CS001", jti)


@pytest.mark.asyncio
async def test_current_token_rotates_and_keeps_one_generation_of_history(
    fake_db, make_user
):
    user = make_user(current_jti="jti-current")
    db = fake_db(user)

    access, refresh = await service.refresh(_refresh_token("jti-current"), db)

    assert access and refresh
    assert not db.deleted, "a healthy rotation must never delete the user"
    # The outgoing token is remembered (as its hash) so a replay can be
    # recognised -- bcrypt salts, so compare by verification, not equality.
    assert service._verify_token_hash("jti-current", user.prev_refresh_token_hash)
    # The newly issued token is the one on record now.
    new_jti = service.decode_token(refresh)["jti"]
    assert service._verify_token_hash(new_jti, user.refresh_token_hash)
    assert not service._verify_token_hash("jti-current", user.refresh_token_hash)


@pytest.mark.asyncio
async def test_replaying_the_rotated_away_token_revokes_the_session_but_keeps_the_user(
    fake_db, make_user
):
    user = make_user(current_jti="jti-new", prev_jti="jti-old")
    db = fake_db(user)

    with pytest.raises(HTTPException) as exc:
        await service.refresh(_refresh_token("jti-old"), db)

    assert exc.value.status_code == 401
    assert not db.deleted, "reuse detection must revoke the session, not the account"
    
    # Session is dead: neither the old nor the new token verifies anymore.
    assert user.prev_refresh_token_hash is None
    assert user.cgisessid == "", "revocation must blank the Koha session marker"

    # Make sure the newly created randomized token hash doesn't match either of the old ones
    assert not service._verify_token_hash("jti-old", user.refresh_token_hash)
    assert not service._verify_token_hash("jti-new", user.refresh_token_hash)


@pytest.mark.asyncio
async def test_stale_token_from_an_older_generation_is_rejected_without_touching_the_session(
    fake_db, make_user
):
    user = make_user(current_jti="jti-current", prev_jti="jti-previous")
    db = fake_db(user)

    with pytest.raises(HTTPException) as exc:
        await service.refresh(_refresh_token("jti-from-the-dawn-of-time"), db)

    assert exc.value.status_code == 401
    assert not db.deleted, "an unknown token is not proof of theft"
    # The live session is untouched: current and previous hashes still stand.
    assert service._verify_token_hash("jti-current", user.refresh_token_hash)
    assert service._verify_token_hash("jti-previous", user.prev_refresh_token_hash)


@pytest.mark.asyncio
async def test_fresh_login_clears_reuse_evidence(monkeypatch, fake_db):
    # login() selects the existing row, then add()/commit()s the new one; the
    # previous generation's hash must be explicitly nulled so a replay of the
    # old session can't be mistaken for reuse of the new one.
    async def _fake_koha_login(_user_id, _password):
        return "cgisess-id", SimpleNamespace(name="Test User", email="t@nitc.ac.in")

    monkeypatch.setattr(service, "_koha_login", _fake_koha_login)

    # Both paths matter: a brand-new account and an existing session row.
    for existing in (None, SimpleNamespace(roll_no="B23CS001", user_type="student")):
        db = fake_db(existing)

        access_token, refresh_token, _ = await service.login(
            "B23CS001", "secret", remember_me=False, db=db
        )

        assert access_token and refresh_token
        assert db.commits
        # A new account is db.add()ed; an existing row is updated in place.
        saved = db.added_user if db.added_user is not None else existing
        assert saved.prev_refresh_token_hash is None
        # And the freshly issued token is the one on record.
        new_jti = service.decode_token(refresh_token)["jti"]
        assert service._verify_token_hash(new_jti, saved.refresh_token_hash)
