"""Structured errors raised by the Koha REST client and their API handler."""

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


class KohaError(Exception):
    """Base class for Koha client errors."""


class KohaApiError(KohaError):
    """A non-2xx response from a Koha REST endpoint."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        error_code: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.error_code = error_code
        super().__init__(message)


class KohaAuthenticationError(KohaApiError):
    """Koha rejected the OAuth2 token (401, after refresh)."""


class KohaPermissionError(KohaApiError):
    """Koha denied the operation due to missing permissions or policy (403)."""


class KohaNotFoundError(KohaApiError):
    """The requested Koha resource does not exist (404)."""


class KohaConflictError(KohaApiError):
    """The operation conflicts with Koha state (409)."""


class KohaServerError(KohaApiError):
    """Koha returned a 5xx response."""


_STATUS_ERRORS = {
    401: KohaAuthenticationError,
    403: KohaPermissionError,
    404: KohaNotFoundError,
    409: KohaConflictError,
}


def koha_api_error(response, action: str) -> KohaApiError:
    """Build a structured error from a Koha HTTP response without exposing PII."""
    status_code = response.status_code
    error_code: str | None = None
    message: str | None = None

    try:
        payload = response.json()
    except ValueError:
        payload = None

    if isinstance(payload, dict):
        raw_code = payload.get("error_code") or payload.get("code")
        if isinstance(raw_code, str) and raw_code.strip():
            error_code = raw_code.strip()[:100]
        raw_message = payload.get("message") or payload.get("error")
        if isinstance(raw_message, str) and raw_message.strip():
            message = raw_message.strip()[:300]

    if not message:
        message = f"Koha {action} failed with status {status_code}"

    error_cls = _STATUS_ERRORS.get(status_code)
    if error_cls is None and status_code >= 500:
        error_cls = KohaServerError
    if error_cls is None:
        error_cls = KohaApiError

    return error_cls(message, status_code=status_code, error_code=error_code)


async def _koha_error_handler(request: Request, exc: KohaApiError) -> JSONResponse:
    """Translate REST failures without reflecting arbitrary Koha response text."""
    status_code = exc.status_code if 400 <= exc.status_code < 500 else 502
    detail_by_status = {
        401: "Koha authentication failed",
        403: "The library system denied this operation",
        404: "The requested library record was not found",
        409: "The library system rejected this conflicting operation",
    }
    detail = detail_by_status.get(
        status_code, "Koha service is temporarily unavailable"
    )
    return JSONResponse(
        status_code=status_code,
        content={"error": exc.error_code or "koha_error", "detail": detail},
    )


async def _koha_transport_error_handler(
    request: Request, exc: httpx.HTTPError
) -> JSONResponse:
    """Normalize network and timeout failures from Koha requests to 502."""
    return JSONResponse(
        status_code=502,
        content={"error": "koha_unavailable", "detail": "Koha service is temporarily unavailable"},
    )


def register_koha_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(KohaApiError, _koha_error_handler)
    app.add_exception_handler(httpx.HTTPError, _koha_transport_error_handler)
