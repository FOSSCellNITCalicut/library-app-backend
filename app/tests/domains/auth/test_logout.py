"""Logout revokes the Koha session without deleting the account."""

import pytest
from fastapi import HTTPException

from app.domains.auth import service


@pytest.mark.asyncio
async def test_logout_revokes_session_but_keeps_user_binding_and_remembered_password(
    monkeypatch, fake_db, make_user
):
    user = make_user(current_jti="jti-live", prev_jti="jti-previous")
    user.cgisessid = "cgisessid-abc"
    user.creds_enc = b"encrypted-password"
    user.google_sub = "google-sub-123"
    db = fake_db(user)

    koha_logouts: list[str] = []

    async def _fake_koha_logout(cgisessid):
        koha_logouts.append(cgisessid)

    # Basically mapping `service._koha_logout` to the new fake method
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
        await service.refresh(service.create_refresh_token("B23CS001", "jti-live"), db)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_logout_without_a_user_row_is_a_noop(monkeypatch, fake_db):
    db = fake_db(None)

    async def _fail_koha_logout(_cgisessid):  # pragma: no cover - must not be called
        raise AssertionError("_koha_logout called without a user row")

    monkeypatch.setattr(service, "_koha_logout", _fail_koha_logout)

    await service.logout("B23CS001", db)

    assert not db.deleted
    assert db.commits == 0
