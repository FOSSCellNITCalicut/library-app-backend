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
from app.domains.auth.errors import KohaSessionExpired


class _Result:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user


class _FakeDb:
    """Just enough AsyncSession for refresh(): execute/commit/delete."""

    def __init__(self, user):
        self.user = user
        self.deleted = False
        self.commits = 0

    async def execute(self, _query):
        return _Result(self.user)

    async def commit(self):
        self.commits += 1

    async def delete(self, _obj):
        self.deleted = True


def _user(current_jti, prev_jti=None):
    return SimpleNamespace(
        roll_no="B23CS001",
        name="Test User",
        user_type="student",
        refresh_token_hash=service._hash_token(current_jti),
        prev_refresh_token_hash=service._hash_token(prev_jti) if prev_jti else None,
    )


def _refresh_token(jti):
    return service.create_refresh_token("B23CS001", jti)


@pytest.mark.asyncio
async def test_current_token_rotates_and_keeps_one_generation_of_history():
    user = _user(current_jti="jti-current")
    db = _FakeDb(user)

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
async def test_replaying_the_rotated_away_token_revokes_the_session_but_keeps_the_user():
    user = _user(current_jti="jti-new", prev_jti="jti-old")
    db = _FakeDb(user)

    with pytest.raises(HTTPException) as exc:
        await service.refresh(_refresh_token("jti-old"), db)

    assert exc.value.status_code == 401
    assert not db.deleted, "reuse detection must revoke the session, not the account"
    # Session is dead: neither the old nor the new token verifies anymore.
    assert user.prev_refresh_token_hash is None
    assert user.cgisessid == "", "revocation must blank the Koha session marker"
    assert not service._verify_token_hash("jti-old", user.refresh_token_hash)
    assert not service._verify_token_hash("jti-new", user.refresh_token_hash)


@pytest.mark.asyncio
async def test_stale_token_from_an_older_generation_is_rejected_without_touching_the_session():
    user = _user(current_jti="jti-current", prev_jti="jti-previous")
    db = _FakeDb(user)

    with pytest.raises(HTTPException) as exc:
        await service.refresh(_refresh_token("jti-from-the-dawn-of-time"), db)

    assert exc.value.status_code == 401
    assert not db.deleted, "an unknown token is not proof of theft"
    # The live session is untouched: current and previous hashes still stand.
    assert service._verify_token_hash("jti-current", user.refresh_token_hash)
    assert service._verify_token_hash("jti-previous", user.prev_refresh_token_hash)


@pytest.mark.asyncio
async def test_fresh_login_clears_reuse_evidence(monkeypatch):
    # login() selects the existing row, then add()/commit()s the new one; the
    # previous generation's hash must be explicitly nulled so a replay of the
    # old session can't be mistaken for reuse of the new one.
    async def _fake_koha_login(_user_id, _password):
        return "cgisess-id", SimpleNamespace(name="Test User", email="t@nitc.ac.in")

    monkeypatch.setattr(service, "_koha_login", _fake_koha_login)

    class _UpsertDb:
        def __init__(self, existing):
            self.existing = existing
            self.added = None
            self.committed = False

        async def execute(self, _query):
            return _Result(self.existing)

        def add(self, user):
            self.added = user

        async def commit(self):
            self.committed = True

    # Both paths matter: a brand-new account and an existing session row.
    for existing in (None, SimpleNamespace(roll_no="B23CS001", user_type="student")):
        db = _UpsertDb(existing)

        access, refresh, _name = await service.login(
            "B23CS001", "secret", remember_me=False, db=db
        )

        assert access and refresh
        assert db.committed
        # A new account is db.add()ed; an existing row is updated in place.
        saved = db.added if db.added is not None else db.existing
        assert saved.prev_refresh_token_hash is None
        # And the freshly issued token is the one on record.
        new_jti = service.decode_token(refresh)["jti"]
        assert service._verify_token_hash(new_jti, saved.refresh_token_hash)


@pytest.mark.asyncio
async def test_logout_revokes_session_but_keeps_user_binding_and_remembered_password(monkeypatch):
    user = _user(current_jti="jti-live", prev_jti="jti-previous")
    user.cgisessid = "cgisessid-abc"
    user.creds_enc = b"encrypted-password"
    user.google_sub = "google-sub-123"
    db = _FakeDb(user)

    koha_logouts: list[str] = []

    async def _fake_koha_logout(cgisessid):
        koha_logouts.append(cgisessid)

    monkeypatch.setattr(service, "_koha_logout", _fake_koha_logout)

    cache_deletes: list[str] = []

    async def _fake_cache_delete(*keys):
        cache_deletes.extend(keys)

    monkeypatch.setattr(service._cache, "delete", _fake_cache_delete)

    await service.logout("B23CS001", db)

    assert koha_logouts == ["cgisessid-abc"]
    assert not db.deleted, "logout must revoke the session, not delete the account"
    # Identity and the remembered Koha password survive; the live
    # sessions do not (blank cgisessid blocks mid-session resurrection).
    assert user.google_sub == "google-sub-123"
    assert user.creds_enc == b"encrypted-password"
    assert user.cgisessid == ""
    assert user.prev_refresh_token_hash is None
    assert not service._verify_token_hash("jti-live", user.refresh_token_hash)
    # Cached patron data must not be served to a still-unexpired access token.
    assert cache_deletes == [
        service._cache.account_key("B23CS001"),
        service._cache.charges_key("B23CS001"),
        service._cache.borrowed_set_key("B23CS001"),
    ]

    # The pre-logout refresh token is dead.
    with pytest.raises(HTTPException) as exc:
        await service.refresh(_refresh_token("jti-live"), db)
    assert exc.value.status_code == 401
    assert not db.deleted


@pytest.mark.asyncio
async def test_logout_without_a_user_row_is_a_noop(monkeypatch):
    db = _FakeDb(None)

    async def _fail_koha_logout(_cgisessid):  # pragma: no cover - must not be called
        raise AssertionError("_koha_logout called without a user row")

    monkeypatch.setattr(service, "_koha_logout", _fail_koha_logout)

    await service.logout("B23CS001", db)

    assert not db.deleted
    assert db.commits == 0


@pytest.mark.asyncio
async def test_reauthenticate_refuses_to_resurrect_a_revoked_session(monkeypatch):
    # After logout/reuse-revocation the remembered password is kept only
    # for the next interactive login; a mid-session call (e.g. via a
    # still-unexpired access token) must not use it to rebuild the
    # Koha session.
    user = _user(current_jti="jti-live")
    user.cgisessid = ""
    user.creds_enc = b"encrypted-password"

    async def _fail_koha_login(*_args):  # pragma: no cover - must not be called
        raise AssertionError("_koha_login called for a revoked session")

    monkeypatch.setattr(service, "_koha_login", _fail_koha_login)

    with pytest.raises(KohaSessionExpired):
        await service.reauthenticate(user, _FakeDb(user))

    assert user.creds_enc == b"encrypted-password", "blocked re-auth must not consume the remembered password"
