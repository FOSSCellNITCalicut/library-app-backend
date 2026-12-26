"""Koha REST patron/circulation client methods and structured errors."""

import asyncio

import httpx
import pytest

from app.core.config import settings
from app.integrations.koha.client import KohaClient
from app.integrations.koha.errors import (
    KohaAuthenticationError,
    KohaConflictError,
    KohaNotFoundError,
    KohaPermissionError,
    KohaServerError,
)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def koha(monkeypatch):
    monkeypatch.setattr(settings, "KOHA_OAUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(settings, "KOHA_OAUTH_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr(settings, "KOHA_BASE_URL", "https://opac.example.org/api/v1/public")
    return None


class RecordingKoha:
    def __init__(self, *, status_by_path=None, reject_tokens=(), body=None):
        self.status_by_path = status_by_path or {}
        self.reject_tokens = set(reject_tokens)
        self.body = body
        self.calls: list[httpx.Request] = []
        self.token_requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.path == "/api/v1/oauth/token":
            self.token_requests += 1
            return httpx.Response(
                200,
                json={"access_token": f"token-{self.token_requests}", "expires_in": 3600},
            )
        auth = request.headers.get("authorization")
        if auth and auth.removeprefix("Bearer ") in self.reject_tokens:
            return httpx.Response(401, json={"error": "Authentication failure."})
        status = self.status_by_path.get((request.method, request.url.path))
        if status is not None:
            return httpx.Response(status, json={"error": "Koha error", "error_code": "denied"})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=self.body if self.body is not None else [])

    def client(self) -> KohaClient:
        client = KohaClient()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return client


def test_patron_lookup_and_read_methods(koha):
    fake = RecordingKoha(
        body={
            "patron_id": 56,
            "firstname": "Adarsh",
            "surname": "P A",
            "email": "adarsh@nitc.ac.in",
        }
    )
    client = fake.client()
    try:
        assert _run(client.get_patron_by_userid("B240119CS")) == {
            "patron_id": 56,
            "firstname": "Adarsh",
            "surname": "P A",
            "email": "adarsh@nitc.ac.in",
        }
        _run(client.get_patron_by_cardnumber("102"))
        _run(client.get_patron(56))
        _run(client.get_patron_checkouts(56))
        _run(client.get_patron_account(56))
        _run(client.get_patron_holds(56))
        _run(client.get_pickup_locations(897))
    finally:
        _run(client.aclose())

    calls = fake.calls[1:]
    assert [(c.method, c.url.path) for c in calls] == [
        ("GET", "/api/v1/patrons"),
        ("GET", "/api/v1/patrons"),
        ("GET", "/api/v1/patrons/56"),
        ("GET", "/api/v1/patrons/56/checkouts"),
        ("GET", "/api/v1/patrons/56/account"),
        ("GET", "/api/v1/patrons/56/holds"),
        ("GET", "/api/v1/biblios/897/pickup_locations"),
    ]
    assert dict(calls[0].url.params) == {"userid": "B240119CS", "_match": "exact"}
    assert dict(calls[1].url.params) == {"cardnumber": "102", "_match": "exact"}
    assert calls[3].headers["x-koha-embed"] == "item,item.biblio,library,renewals"
    assert dict(calls[5].url.params) == {"old": "false"}
    assert calls[5].headers["x-koha-embed"] == "biblio,pickup_library,item,+strings"


def test_hold_and_renewal_write_methods(koha):
    fake = RecordingKoha(body={"hold_id": 12})
    client = fake.client()
    try:
        assert _run(client.place_hold({"patron_id": 56, "biblio_id": 897, "pickup_library_id": "MAIN"})) == {
            "hold_id": 12
        }
        assert _run(client.cancel_hold(12)) is None
        assert _run(client.renew_checkout(23)) == {"hold_id": 12}
    finally:
        _run(client.aclose())

    calls = fake.calls[1:]
    assert [(c.method, c.url.path) for c in calls] == [
        ("POST", "/api/v1/holds"),
        ("DELETE", "/api/v1/holds/12"),
        ("POST", "/api/v1/checkouts/23/renewal"),
    ]
    assert calls[0].content == b'{"patron_id": 56, "biblio_id": 897, "pickup_library_id": "MAIN"}'


@pytest.mark.parametrize(
    "status,expected",
    [
        (403, KohaPermissionError),
        (404, KohaNotFoundError),
        (409, KohaConflictError),
        (500, KohaServerError),
    ],
)
def test_rest_errors_are_structured(koha, status, expected):
    fake = RecordingKoha(status_by_path={("POST", "/api/v1/holds"): status})
    client = fake.client()
    try:
        with pytest.raises(expected) as exc_info:
            _run(client.place_hold({"patron_id": 56, "biblio_id": 897}))
        assert exc_info.value.status_code == status
        assert exc_info.value.error_code == "denied"
    finally:
        _run(client.aclose())


def test_delete_refreshes_rejected_token(koha):
    fake = RecordingKoha(reject_tokens={"stale-token"})
    client = fake.client()
    client._access_token = "stale-token"
    client._expires_at = float("inf")
    try:
        _run(client.cancel_hold(12))
    finally:
        _run(client.aclose())

    delete_calls = [c for c in fake.calls if c.method == "DELETE"]
    assert [c.headers["authorization"] for c in delete_calls] == ["Bearer stale-token", "Bearer token-1"]
    assert fake.token_requests == 1


def test_401_after_refresh_raises_authentication_error(koha):
    fake = RecordingKoha(status_by_path={("GET", "/api/v1/patrons/56"): 401})
    client = fake.client()
    try:
        with pytest.raises(KohaAuthenticationError):
            _run(client.get_patron(56))
    finally:
        _run(client.aclose())
