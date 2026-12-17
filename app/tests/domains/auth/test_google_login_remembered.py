"""Google login with a remembered Koha password.

With no explicit password supplied, a student login tries the
remember-me password kept across logout if one is stored, otherwise
the roll-number default; failure of either asks the app to prompt
(`password_required`).
"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.domains.auth import service
from app.domains.auth.crypto import decrypt_password, encrypt_password
from app.domains.auth.errors import KohaAuthError

ROLL_NO = "B23CS001"
STORED_PASSWORD = "stored-secret"
STUDENT_EMAIL = "alex_B23CS001@nitc.ac.in"


class _Result:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user


class _FakeDb:
    """Every select returns the same user row (linked == existing here)."""

    def __init__(self, user):
        self.user = user
        self.commits = 0

    async def execute(self, _query):
        return _Result(self.user)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass

    def add(self, user):
        self.added = user


def _student_user(creds_enc):
    return SimpleNamespace(
        roll_no=ROLL_NO,
        emp_id=None,
        cgisessid="",
        name="Test User",
        email="alex@nitc.ac.in",
        google_sub="google-sub-1",
        is_google_verified=True,
        user_type="student",
        last_verified_at=None,
        creds_enc=creds_enc,
        refresh_token_hash="old-hash",
        prev_refresh_token_hash=None,
    )


@pytest.fixture
def _encryption_key(monkeypatch):
    monkeypatch.setattr(settings, "CREDS_ENCRYPTION_KEY", "11" * 32)


def _verify_student(monkeypatch):
    monkeypatch.setattr(
        service,
        "verify_google_id_token",
        lambda _token: {"sub": "google-sub-1", "email": STUDENT_EMAIL},
    )


@pytest.mark.asyncio
async def test_remembered_password_logs_in_without_prompt(_encryption_key, monkeypatch):
    user = _student_user(encrypt_password(STORED_PASSWORD))
    db = _FakeDb(user)
    _verify_student(monkeypatch)

    attempts: list[tuple[str, str]] = []

    async def _fake_koha_login(koha_user_id, password):
        attempts.append((koha_user_id, password))
        return "new-session", SimpleNamespace(name="Test User", email="alex@nitc.ac.in")

    monkeypatch.setattr(service, "_koha_login", _fake_koha_login)

    access, refresh, returned = await service.google_login(
        id_token="whatever", emp_id=None, password=None, remember_me=True, db=db
    )

    assert access and refresh
    assert returned is user
    # Stored password tried first -- the roll-number default never reached.
    assert attempts == [(ROLL_NO, STORED_PASSWORD)]
    assert user.cgisessid == "new-session"
    # remember_me=True re-stores the (same) password encrypted.
    assert decrypt_password(user.creds_enc) == STORED_PASSWORD


@pytest.mark.asyncio
async def test_stale_remembered_password_asks_for_password_and_is_cleared(
    _encryption_key, monkeypatch
):
    user = _student_user(encrypt_password(STORED_PASSWORD))
    db = _FakeDb(user)
    _verify_student(monkeypatch)

    attempts: list[str] = []

    async def _fake_koha_login(_koha_user_id, password):
        attempts.append(password)
        raise KohaAuthError()  # password changed on Koha's side

    monkeypatch.setattr(service, "_koha_login", _fake_koha_login)

    with pytest.raises(KohaAuthError) as exc:
        await service.google_login(
            id_token="whatever", emp_id=None, password=None, remember_me=True, db=db
        )

    assert exc.value.detail == {"code": "password_required", "user_type": "student"}
    # Only the remembered password was tried -- no roll-number second guess.
    assert attempts == [STORED_PASSWORD]
    assert user.creds_enc is None


@pytest.mark.asyncio
async def test_no_remembered_password_uses_roll_number_default(monkeypatch):
    user = _student_user(creds_enc=None)
    db = _FakeDb(user)
    _verify_student(monkeypatch)

    attempts: list[str] = []

    async def _fake_koha_login(_koha_user_id, password):
        attempts.append(password)
        if password != ROLL_NO:
            raise KohaAuthError()
        return "new-session", SimpleNamespace(name="Test User", email="alex@nitc.ac.in")

    monkeypatch.setattr(service, "_koha_login", _fake_koha_login)

    access, refresh, _returned = await service.google_login(
        id_token="whatever", emp_id=None, password=None, remember_me=False, db=db
    )

    assert access and refresh
    assert attempts == [ROLL_NO]
    assert user.cgisessid == "new-session"


@pytest.mark.asyncio
async def test_faculty_without_password_still_gets_428(monkeypatch):
    db = _FakeDb(None)
    monkeypatch.setattr(
        service,
        "verify_google_id_token",
        lambda _token: {"sub": "google-sub-2", "email": "professor@nitc.ac.in"},
    )

    async def _fail_koha_login(*_args):  # pragma: no cover - must not be called
        raise AssertionError("_koha_login called for faculty without credentials")

    monkeypatch.setattr(service, "_koha_login", _fail_koha_login)

    with pytest.raises(HTTPException) as exc:
        await service.google_login(
            id_token="whatever", emp_id=None, password=None, remember_me=False, db=db
        )

    assert exc.value.status_code == 428
