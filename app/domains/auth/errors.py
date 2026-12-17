"""Koha OPAC authentication errors and their FastAPI handlers.

Raising code (``app/domains/auth/service.py``) raises these domain errors
instead of converting them to ``HTTPException`` at each call site; the
handlers registered here render them uniformly as ``401`` responses with
the same ``{"detail": ...}`` body shape FastAPI produces for
``HTTPException``.
"""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

__all__ = [
    "KohaAuthError",
    "KohaSessionExpired",
    "register_koha_error_handlers",
]


class KohaAuthError(Exception):
    """Raised when Koha rejects credentials. Never retried -- retrying a
    wrong password just hammers Koha for no benefit.

    ``detail`` is the response detail to render. Callers with a
    context-specific payload (e.g. Google login's
    ``{"code": "password_required", ...}``) pass it explicitly; otherwise
    the default invalid-credentials message is used.
    """

    def __init__(self, detail: Any = "Invalid roll number or password") -> None:
        self.detail = detail
        super().__init__(detail)


class KohaSessionExpired(Exception):
    """
    Raised by Koha-authenticated calls when the stored CGISESSID is no
    longer valid -- e.g. Koha returned its login page instead of the
    expected data.

    call_with_koha_retry() catches this, re-authenticates using stored
    "remember me" credentials if available, and retries once. If it still
    propagates (no stored credentials, re-authentication failed, or the
    retry hit the same stale session), the handler below renders it as
    ``401`` "Session expired, please log in again".
    """

    def __init__(self, detail: str = "Session expired, please log in again") -> None:
        self.detail = detail
        super().__init__(detail)


async def _koha_auth_error_handler(request: Request, exc: KohaAuthError) -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": exc.detail})


async def _koha_session_expired_handler(
    request: Request, 
    exc: KohaSessionExpired
) -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": exc.detail})


def register_koha_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(KohaAuthError, _koha_auth_error_handler)
    app.add_exception_handler(KohaSessionExpired, _koha_session_expired_handler)
