"""Re-authentication must not resurrect a revoked session."""

import pytest

from app.domains.auth import service
from app.domains.auth.errors import KohaSessionExpired


@pytest.mark.asyncio
async def test_reauthenticate_refuses_to_resurrect_a_revoked_session(
    monkeypatch, fake_db, make_user
):
    # After logout/reuse-revocation the remembered password is kept only
    # for the next interactive login; a mid-session call (e.g. via a
    # still-unexpired access token) must not use it to rebuild the
    # Koha session.
    user = make_user(current_jti="jti-live")
    user.cgisessid = ""
    user.creds_enc = b"encrypted-password"

    async def _fail_koha_login(*_args):  # pragma: no cover - must not be called
        raise AssertionError("_koha_login called for a revoked session")

    monkeypatch.setattr(service, "_koha_login", _fail_koha_login)

    with pytest.raises(KohaSessionExpired):
        await service.reauthenticate(user, fake_db(user))

    assert user.creds_enc == b"encrypted-password", "blocked re-auth must not consume the remembered password"
