"""Koha client OAuth2 client-credentials behaviour (Bearer sync auth)."""

import asyncio

import httpx

from app.core.config import settings
from app.integrations.koha.client import (
    KohaClient,
    default_api_base_url,
    default_token_url,
)


def _run(coro):
    return asyncio.run(coro)


def test_default_api_base_url_uses_origin_of_base_url():
    assert (
        default_api_base_url("https://opac.example.org/api/v1/public")
        == "https://opac.example.org/api/v1"
    )
    assert (
        default_api_base_url("http://4.240.109.33:7002/api/v1/public")
        == "http://4.240.109.33:7002/api/v1"
    )


def test_default_token_url_uses_origin_of_base_url():
    assert (
        default_token_url("https://opac.example.org/api/v1/public")
        == "https://opac.example.org/api/v1/oauth/token"
    )
    assert (
        default_token_url("http://4.240.109.33:7002/api/v1/public")
        == "http://4.240.109.33:7002/api/v1/oauth/token"
    )


class FakeKoha:
    """Minimal Koha: a token endpoint plus a public endpoint that needs auth."""

    def __init__(self, *, anonymous_allowed: bool = False, reject_tokens=()):
        self.anonymous_allowed = anonymous_allowed
        self.reject_tokens = set(reject_tokens)
        self.token_requests = 0
        self.authorization_headers: list[str | None] = []
        self.request_body: dict[str, str] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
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
        if auth is None and not self.anonymous_allowed:
            return httpx.Response(401, json={"error": "Authentication failure."})
        if auth and auth.removeprefix("Bearer ") in self.reject_tokens:
            return httpx.Response(401, json={"error": "Authentication failure."})
        return httpx.Response(200, json=[{"item_id": 1}])

    def client(self) -> KohaClient:
        client = KohaClient()
        client.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler),
            base_url=settings.KOHA_BASE_URL,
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


def test_no_header_when_credentials_are_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "KOHA_OAUTH_CLIENT_ID", None)
    monkeypatch.setattr(settings, "KOHA_OAUTH_CLIENT_SECRET", None)
    fake = FakeKoha(anonymous_allowed=True)
    client = fake.client()
    try:
        assert _run(client.get_items(page=2)) == [{"item_id": 1}]
    finally:
        _run(client.aclose())

    assert fake.token_requests == 0
    assert fake.authorization_headers == [None]


def test_broken_token_endpoint_does_not_crash_the_client(monkeypatch):
    """A 400 from /oauth/token must not stop the sync workers."""
    _use_credentials(monkeypatch)
    fake = FakeKoha(anonymous_allowed=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/oauth/token":
            fake.token_requests += 1
            return httpx.Response(400, json={"error": "Unimplemented grant type"})
        return fake.handler(request)

    client = KohaClient()
    client.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url=settings.KOHA_BASE_URL
    )
    try:
        assert _run(client.get_items(page=1)) == [{"item_id": 1}]
    finally:
        _run(client.aclose())

    assert fake.token_requests == 1
    assert fake.authorization_headers == [None]


def test_checkout_books_live():
    checkouts = [
        (56, "83885"),
        (57, "BB5135"),
        (58, "MS128"),
        (55, "19679"),
    ]

    async def run():
        client = KohaClient()
        failures = []
        try:
            # comment out the checking loop to verify in koha admin page after checkout test

            #checkout all the above books
            for patron_id, external_id in checkouts:
                result = await client.checkout(patron_id, external_id, "LIB")
                print(f"patron_id={patron_id} external_id={external_id}: {result}")
                if not isinstance(result, dict) or not result.get("checkout_id"):
                    failures.append((patron_id, external_id, result))

            #checkin back
            for patron_id, external_id in checkouts:
                            result = await client.checkin(external_id, "LIB")
                            print(f"patron_id={patron_id} external_id={external_id}: {result}")
                            if not isinstance(result, dict) or not result.get("checkin_id"):
                                failures.append((patron_id, external_id, result))
        finally:
            await client.aclose()

        assert not failures, f"Failed checkouts: {failures}"

    _run(run())


def test_configured_api_base_url_overrides_derived_base(monkeypatch):
    _use_credentials(monkeypatch)
    monkeypatch.setattr(
        settings, "KOHA_API_BASE_URL", "https://api.example.org/api/v1/"
    )
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/oauth/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "token-1",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        seen.append(request)
        return httpx.Response(201, json={"ok": True})

    client = KohaClient()
    client.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url=settings.KOHA_BASE_URL
    )
    try:
        assert _run(client.checkout(56, "83885", "LIB")) == {"ok": True}
    finally:
        _run(client.aclose())

    assert client.api_base_url == "https://api.example.org/api/v1"
    assert client.token_url == "https://api.example.org/api/v1/oauth/token"
    assert str(seen[0].url) == "https://api.example.org/api/v1/checkouts"
