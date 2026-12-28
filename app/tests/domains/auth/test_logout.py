"""Logout revokes the app refresh session and invalidates cached patron data."""

import pytest
from fastapi import HTTPException

from app.domains.auth import service


@pytest.mark.asyncio
async def test_logout_revokes_session_and_keeps_user_binding(
    monkeypatch, fake_db, make_user
):
    user = make_user(current_jti="jti-live", prev_jti="jti-previous")
    user.google_sub = "google-sub-123"
    db = fake_db(user)

    cache_deletes: list[str] = []

    async def _fake_cache_delete(*keys):
        cache_deletes.extend(keys)

    monkeypatch.setattr(service._cache, "delete", _fake_cache_delete)

    await service.logout("B23CS001", db)

    assert not db.deleted, "logout must revoke the session, not delete the account"
    assert user.google_sub == "google-sub-123"
    assert user.prev_refresh_token_hash is None
    assert not service._verify_token_hash("jti-live", user.refresh_token_hash)
    assert cache_deletes == [
        service._cache.account_key("B23CS001"),
        service._cache.charges_key("B23CS001"),
        service._cache.borrowed_set_key("B23CS001"),
    ]

    with pytest.raises(HTTPException) as exc:
        await service.refresh(service.create_refresh_token("B23CS001", "jti-live"), db)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_logout_without_a_user_row_is_a_noop(monkeypatch, fake_db):
    db = fake_db(None)

    async def _fail_cache_delete(*_keys):
        raise AssertionError("cache invalidation should not run without a user row")

    monkeypatch.setattr(service._cache, "delete", _fail_cache_delete)

    await service.logout("B23CS001", db)

    assert not db.deleted
    assert db.commits == 0
