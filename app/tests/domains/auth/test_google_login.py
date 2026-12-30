from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.domains.auth import service


@pytest.mark.asyncio
async def test_google_login_uses_student_identity_and_rotates_session(
    monkeypatch, fake_db
):
    user = SimpleNamespace(
        roll_no="B24CS001",
        name="Existing Name",
        email="old@nitc.ac.in",
        user_type="student",
        emp_id=None,
        google_sub=None,
        refresh_token_hash="old-hash",
        prev_refresh_token_hash="previous-hash",
    )
    db = fake_db(user)
    monkeypatch.setattr(
        service,
        "verify_google_id_token",
        lambda _token: {
            "sub": "google-sub-1",
            "email": "alex_b24cs001@nitc.ac.in",
            "name": "Alex Student",
        },
    )
    linked: list[str] = []

    async def _link_patron(returned_user, _db):
        linked.append(returned_user.roll_no)

    monkeypatch.setattr(service, "_link_koha_patron", _link_patron)

    access, refresh, returned = await service.google_login(
        id_token="signed-google-token", emp_id=None, db=db
    )

    assert access and refresh
    assert returned is user
    assert user.roll_no == "B24CS001"
    assert user.name == "Alex Student"
    assert user.email == "alex_b24cs001@nitc.ac.in"
    assert user.google_sub == "google-sub-1"
    assert user.last_login_at is not None
    assert user.prev_refresh_token_hash is None
    new_jti = service.decode_token(refresh)["jti"]
    assert service._verify_token_hash(new_jti, user.refresh_token_hash)
    assert linked == ["B24CS001"]


@pytest.mark.asyncio
async def test_google_login_requires_faculty_employee_id(monkeypatch, fake_db):
    db = fake_db(None)
    monkeypatch.setattr(
        service,
        "verify_google_id_token",
        lambda _token: {
            "sub": "google-faculty",
            "email": "faculty@nitc.ac.in",
            "name": "Faculty Member",
        },
    )

    with pytest.raises(HTTPException) as exc:
        await service.google_login(id_token="signed-google-token", emp_id=None, db=db)

    assert exc.value.status_code == 428
    assert exc.value.detail == {
        "code": "faculty_credentials_required",
        "user_type": "faculty",
    }
    assert db.commits == 0
