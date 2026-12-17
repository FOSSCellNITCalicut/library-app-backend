"""
Regression tests for the Koha OPAC login POST.

The hosted Koha runs 26.11, which differs from the OPAC this endpoint was
written against in two ways that both break authentication:

  * the login fields were renamed (`userid`/`password` -> `login_userid`/
    `login_password`) and a `login_op=cud-login` marker is now required,
    otherwise C4::Auth blanks the credentials before checking them;
  * the login POST is rejected with 403 unless it echoes the CSRF token
    fetched for the same CGISESSID.

Both are exercised here with httpx's MockTransport so the tests stay offline
and deterministic.
"""

from collections.abc import Callable
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.domains.auth.errors import KohaAuthError
from app.domains.auth.koha_opac import _koha_login

LOGIN_URL = "http://koha.test/cgi-bin/koha/opac-user.pl"

# Minimal but structurally faithful login page: it carries the CSRF token the
# backend must echo back and the id="userid" input used to detect that Koha
# served the login form instead of the account page.
MODERN_LOGIN_PAGE = """
<html><body>
  <form action="/cgi-bin/koha/opac-user.pl" method="post">
    <input type="hidden" name="csrf_token" value="TOKEN" />
    <input type="hidden" name="login_op" value="cud-login" />
    <input type="text" id="userid" name="login_userid" />
    <input type="password" id="password" name="login_password" />
  </form>
</body></html>
"""

# What Koha re-renders when the credentials are wrong: the login form again,
# with the failure message on top.
MODERN_LOGIN_FAILED = MODERN_LOGIN_PAGE.replace(
    "</body>",
    '<div class="alert alert-info">You entered an incorrect username or password.</div></body>',
)

# Authenticated opac-user.pl: no id="userid" anywhere, which is what tells the
# backend the session was accepted.
ACCOUNT_PAGE = """
<html><body>
  <div class="userlabel">Welcome, Test User</div>
  <table id="checkoutst"><tbody></tbody></table>
</body></html>
"""

# <= 23.11 OPAC: no CSRF token anywhere, old field names, 302 instead of 303.
LEGACY_LOGIN_PAGE = """
<html><body>
  <form action="/cgi-bin/koha/opac-user.pl" method="post">
    <input type="text" id="userid" name="userid" />
    <input type="password" id="password" name="password" />
  </form>
</body></html>
"""

VALID_USER = "B23CS001"
VALID_PASSWORD = "secret"


def _form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


class KohaStub:
    """Mutable state shared by the handler closures.

    Every GET of the login form issues a *new* CSRF token, the way Koha's
    session-bound tokens behave, so a backend that reuses a token from an
    earlier session fails the test instead of passing by luck.
    """

    def __init__(self, csrf_rejects: int = 0) -> None:
        self.csrf_rejects = csrf_rejects
        self.version = 0
        self.expected_token = ""
        self.posts: list[dict[str, str]] = []


def modern_handler(csrf_rejects: int = 0) -> tuple[KohaStub, Callable]:
    """Build (state, handler) for a Koha >= 24.05 OPAC."""
    stub = KohaStub(csrf_rejects=csrf_rejects)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            cookie = request.headers.get("cookie", "")
            if "CGISESSID=auth-session" in cookie:
                return httpx.Response(200, text=ACCOUNT_PAGE)
            # A fresh session, and a fresh token for it.
            stub.version += 1
            stub.expected_token = f"tok-{stub.version}"
            page = MODERN_LOGIN_PAGE.replace("TOKEN", stub.expected_token)
            return httpx.Response(
                200,
                text=page,
                headers={"set-cookie": "CGISESSID=new-session; path=/"},
            )

        form = _form(request)
        stub.posts.append(form)

        # Koha binds the token to the session that fetched it and answers 403
        # (kohaerrors/403.pl) when it doesn't match.
        if stub.csrf_rejects > 0:
            stub.csrf_rejects -= 1
            return httpx.Response(403, text=MODERN_LOGIN_PAGE)
        if form.get("csrf_token") != stub.expected_token:
            return httpx.Response(403, text=MODERN_LOGIN_PAGE)

        if form.get("login_userid") == VALID_USER and form.get("login_password") == VALID_PASSWORD:
            return httpx.Response(
                303,
                headers={
                    "location": "/cgi-bin/koha/opac-user.pl",
                    "set-cookie": "CGISESSID=auth-session; path=/",
                },
            )
        return httpx.Response(200, text=MODERN_LOGIN_FAILED)

    return stub, handler


def legacy_handler() -> tuple[KohaStub, Callable]:
    """Build (state, handler) for a Koha <= 23.11 OPAC: no CSRF token."""
    stub = KohaStub()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            cookie = request.headers.get("cookie", "")
            if "CGISESSID=old-auth" in cookie:
                return httpx.Response(200, text=ACCOUNT_PAGE)
            return httpx.Response(
                200,
                text=LEGACY_LOGIN_PAGE,
                headers={"set-cookie": "CGISESSID=old-session; path=/"},
            )

        form = _form(request)
        stub.posts.append(form)
        if form.get("userid") == VALID_USER and form.get("password") == VALID_PASSWORD:
            return httpx.Response(
                302,
                headers={
                    "location": "/cgi-bin/koha/opac-user.pl",
                    "set-cookie": "CGISESSID=old-auth; path=/",
                },
            )
        return httpx.Response(200, text=LEGACY_LOGIN_PAGE)

    return stub, handler


@pytest.fixture
def route(monkeypatch) -> Callable[[Callable], None]:
    """Point httpx.AsyncClient at a MockTransport for the duration of a test."""

    def _route(handler: Callable) -> None:
        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient

        def factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", factory)

    return _route


@pytest.mark.asyncio
async def test_login_sends_modern_field_names_and_session_csrf(route) -> None:
    stub, handler = modern_handler()
    route(handler)

    cgisessid, account = await _koha_login(VALID_USER, VALID_PASSWORD)

    # Only a correctly-shaped POST gets a 303 out of the stub, so reaching
    # here proves the field names and marker were accepted.
    assert cgisessid == "auth-session"
    assert account.name == "Test User"

    posted = stub.posts[0]
    assert posted["login_userid"] == VALID_USER
    assert posted["login_password"] == VALID_PASSWORD
    assert posted["login_op"] == "cud-login"
    assert posted["koha_login_context"] == "opac"
    # The token must be the one issued for this session, not a stale one.
    assert posted["csrf_token"] == "tok-1"


@pytest.mark.asyncio
async def test_stale_csrf_token_is_refreshed_before_giving_up(route) -> None:
    """A rejected token must trigger a fresh form fetch, not a 502."""
    stub, handler = modern_handler(csrf_rejects=1)
    route(handler)

    cgisessid, account = await _koha_login(VALID_USER, VALID_PASSWORD)

    assert cgisessid == "auth-session"
    assert account.name == "Test User"
    # first POST rejected, second one carries the token from the second GET
    assert len(stub.posts) == 2
    assert stub.posts[0]["csrf_token"] == "tok-1"
    assert stub.posts[1]["csrf_token"] == "tok-2"


@pytest.mark.asyncio
async def test_invalid_credentials_raise_without_retry(route) -> None:
    stub, handler = modern_handler()
    route(handler)

    with pytest.raises(KohaAuthError):
        await _koha_login(VALID_USER, "wrong-password")

    # Wrong credentials are definitive: exactly one POST, no backoff loop.
    assert len(stub.posts) == 1


@pytest.mark.asyncio
async def test_persistent_csrf_rejection_fails_loudly(route, monkeypatch) -> None:
    """A login that keeps coming back 403 must surface as a 502, never as a
    bogus 'successful' session."""
    monkeypatch.setattr(settings, "MAX_KOHA_LOGIN_RETRIES", 1)
    stub, handler = modern_handler(csrf_rejects=99)
    route(handler)

    with pytest.raises(HTTPException) as excinfo:
        await _koha_login(VALID_USER, VALID_PASSWORD)

    assert excinfo.value.status_code == 502


@pytest.mark.asyncio
async def test_legacy_opac_without_csrf_still_logs_in(route) -> None:
    """Koha <= 23.11 has no CSRF token and reads the old field names."""
    stub, handler = legacy_handler()
    route(handler)

    cgisessid, _ = await _koha_login(VALID_USER, VALID_PASSWORD)

    assert cgisessid == "old-auth"
    assert stub.posts[0]["userid"] == VALID_USER
    assert stub.posts[0]["password"] == VALID_PASSWORD
    assert "csrf_token" not in stub.posts[0]
