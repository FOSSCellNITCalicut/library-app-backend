"""Shared stubs for auth-service unit tests."""

from types import SimpleNamespace

import pytest

from app.domains.auth import service


class FakeResult:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user


class FakeDb:
    """Minimal AsyncSession stub: every select returns the same user row."""

    def __init__(self, user):
        self.user = user
        self.added_user = None
        self.deleted = False
        self.commits = 0

    async def execute(self, _query):
        return FakeResult(self.user)

    async def commit(self):
        self.commits += 1

    def add(self, user):
        self.added_user = user

    async def delete(self, _obj):
        self.deleted = True


@pytest.fixture
def fake_db():
    """Factory for an AsyncSession stub preloaded with one user row."""
    return FakeDb


@pytest.fixture
def make_user():
    """Factory for a user row carrying refresh-token hashes."""

    def _make_user(current_jti, prev_jti=None):
        return SimpleNamespace(
            roll_no="B23CS001",
            name="Test User",
            user_type="student",
            refresh_token_hash=service._hash_token(current_jti),
            prev_refresh_token_hash=(
                service._hash_token(prev_jti) if prev_jti else None
            ),
        )

    return _make_user
