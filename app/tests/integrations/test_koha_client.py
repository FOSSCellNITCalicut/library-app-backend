"""Koha client OAuth2 client-credentials behaviour (Bearer sync auth)."""

import asyncio

import httpx
import pytest

from app.core.config import settings
from app.integrations.koha.client import KohaClient, KohaServerError
from app.integrations.koha.errors import (
    KohaAuthenticationError,
    KohaConflictError,
    KohaNotFoundError,
    KohaPermissionError,
)
from app.integrations.koha.urls import absolute_api_url


def _run(coro):
    return asyncio.run(coro)


def test_absolute_api_url_uses_origin_of_base_url():
    assert (
        absolute_api_url("https://opac.example.org/api/v1/public", "/api/v1/oauth/token")
        == "https://opac.example.org/api/v1/oauth/token"
    )
    assert (
        absolute_api_url("http://4.240.109.33:7002/api/v1/public", "/api/v1/oauth/token")
        == "http://4.240.109.33:7002/api/v1/oauth/token"
    )


class FakeKoha:
    """Minimal Koha: a token endpoint plus a public endpoint that needs auth."""

    def __init__(self, *, reject_tokens=()):
        self.reject_tokens = set(reject_tokens)
        self.token_requests = 0
        self.authorization_headers: list[str | None] = []
        self.request_body: dict[str, str] = {}
        self.paths: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == "/api/v1/oauth/token":
            self.token_requests += 1
            body = dict(
                part.split("=", 1) for part in request.content.decode().split("&")
            )
            self.request_body = body
            token = f"token-{self.token_requests}"
            return httpx.Response(
                200,
                json={"access_token": token, "token_type": "Bearer", "expires_in": 3600},
            )

        auth = request.headers.get("authorization")
        self.authorization_headers.append(auth)
        if auth is None:
            return httpx.Response(401, json={"error": "Authentication failure."})
        if auth and auth.removeprefix("Bearer ") in self.reject_tokens:
            return httpx.Response(401, json={"error": "Authentication failure."})
        return httpx.Response(200, json=[{"item_id": 1}])

    def client(self) -> KohaClient:
        client = KohaClient()
        client.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler),
        )
        return client


def _use_credentials(monkeypatch) -> None:
    monkeypatch.setattr(settings, "KOHA_OAUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(settings, "KOHA_OAUTH_CLIENT_SECRET", "test-client-secret")


def test_token_is_fetched_once_and_cached(monkeypatch):
    _use_credentials(monkeypatch)
    fake = FakeKoha()
    client = fake.client()
    try:
        for _ in range(3):
            assert _run(client.get_items(page=1)) == [{"item_id": 1}]
    finally:
        _run(client.aclose())

    assert fake.token_requests == 1
    assert fake.request_body["grant_type"] == "client_credentials"
    assert fake.request_body["client_id"] == "test-client-id"
    assert fake.request_body["client_secret"] == "test-client-secret"
    assert fake.authorization_headers == ["Bearer token-1"] * 3


def test_rejected_token_is_refreshed_and_request_retried(monkeypatch):
    _use_credentials(monkeypatch)
    fake = FakeKoha(reject_tokens={"stale-token"})
    client = fake.client()
    try:
        # Pretend we hold a token Koha no longer accepts (rotated/revoked key).
        client._access_token = "stale-token"
        client._expires_at = float("inf")

        assert _run(client.get_items(page=1)) == [{"item_id": 1}]
    finally:
        _run(client.aclose())

    assert fake.authorization_headers == ["Bearer stale-token", "Bearer token-1"]
    assert fake.token_requests == 1


def test_raises_when_oauth_credentials_are_not_configured(monkeypatch):
    """Without OAuth credentials the client must fail loudly instead of
    silently making an anonymous request."""
    monkeypatch.setattr(settings, "KOHA_OAUTH_CLIENT_ID", None)
    monkeypatch.setattr(settings, "KOHA_OAUTH_CLIENT_SECRET", None)
    fake = FakeKoha()
    client = fake.client()
    try:
        with pytest.raises(
            RuntimeError, match="Koha OAuth credentials are not configured"
        ):
            _run(client.get_items(page=2))
    finally:
        _run(client.aclose())

    assert fake.token_requests == 0
    assert fake.authorization_headers == []
    assert fake.paths == []


def test_broken_token_endpoint_raises_instead_of_anonymous_fallback(monkeypatch):
    """A 400 from /oauth/token must surface as an error instead of
    silently proceeding with an anonymous request."""
    _use_credentials(monkeypatch)
    fake = FakeKoha()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/oauth/token":
            fake.token_requests += 1
            return httpx.Response(400, json={"error": "Unimplemented grant type"})
        return fake.handler(request)

    client = KohaClient()
    client.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(KohaServerError, match="Failed to obtain Koha access token"):
            _run(client.get_items(page=1))
    finally:
        _run(client.aclose())

    assert fake.token_requests == 1
    assert fake.authorization_headers == []


def test_checkout_posts_outside_public_namespace(monkeypatch):
    """Checkouts are a staff endpoint: POST /api/v1/checkouts, not
    /api/v1/public/checkouts (which the public base_url would produce)."""
    _use_credentials(monkeypatch)
    monkeypatch.setattr(
        settings, "KOHA_BASE_URL", "https://opac.example.org/api/v1/public"
    )
    fake = FakeKoha()
    client = fake.client()
    try:
        _run(client.checkout(patron_id=55, external_id="83885", library="MAIN"))
    finally:
        _run(client.aclose())

    assert "/api/v1/checkouts" in fake.paths
    assert "/api/v1/public/checkouts" not in fake.paths


def test_checkin_posts_outside_public_namespace(monkeypatch):
    _use_credentials(monkeypatch)
    monkeypatch.setattr(
        settings, "KOHA_BASE_URL", "https://opac.example.org/api/v1/public"
    )
    fake = FakeKoha()
    client = fake.client()
    try:
        _run(client.checkin(external_id="83885", library="MAIN"))
    finally:
        _run(client.aclose())

    assert "/api/v1/checkins" in fake.paths
    assert "/api/v1/public/checkins" not in fake.paths


def test_get_items_uses_authenticated_api_namespace(monkeypatch):
    _use_credentials(monkeypatch)
    monkeypatch.setattr(
        settings, "KOHA_BASE_URL", "https://opac.example.org/api/v1/public"
    )
    fake = FakeKoha()
    client = fake.client()
    try:
        assert _run(client.get_items(page=1)) == [{"item_id": 1}]
    finally:
        _run(client.aclose())

    assert "/api/v1/items" in fake.paths
    assert "/api/v1/public/items" not in fake.paths


@pytest.mark.parametrize(
    "status,expected",
    [
        (401, KohaAuthenticationError),
        (403, KohaPermissionError),
        (404, KohaNotFoundError),
        (409, KohaConflictError),
        (500, KohaServerError),
    ],
)
@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.get_items(page=1),
        lambda c: c.get_availability(biblio_id=897),
        lambda c: c.get_metadata(biblio_id=897),
        lambda c: c.checkout(patron_id=55, external_id="83885", library="MAIN"),
        lambda c: c.checkin(external_id="83885", library="MAIN"),
    ],
)
def test_all_methods_raise_structured_errors(monkeypatch, call, status, expected):
    """Every Koha REST call maps non-2xx responses to the same structured errors."""
    _use_credentials(monkeypatch)
    fake = FakeKoha()
    auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/oauth/token":
            return fake.handler(request)
        auth_headers.append(request.headers.get("authorization"))
        return httpx.Response(status, json={"error": "Koha error", "error_code": "denied"})

    client = KohaClient()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(expected) as exc_info:
            _run(call(client))
        assert exc_info.value.status_code == status
        assert exc_info.value.error_code == "denied"
    finally:
        _run(client.aclose())
    assert auth_headers
    assert all(header and header.startswith("Bearer ") for header in auth_headers)
    if status == 401:
        assert len(auth_headers) == 2
    else:
        assert auth_headers == ["Bearer token-1"]


def test_availability_timeout_raises_structured_server_error(monkeypatch):
    _use_credentials(monkeypatch)
    fake = FakeKoha()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/oauth/token":
            return fake.handler(request)
        raise httpx.ReadTimeout("timed out")

    client = KohaClient()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(KohaServerError) as exc_info:
            _run(client.get_availability(biblio_id=897))
        assert exc_info.value.status_code == 502
    finally:
        _run(client.aclose())
