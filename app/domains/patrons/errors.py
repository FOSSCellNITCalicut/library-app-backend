"""Patron resolution errors and their FastAPI handlers."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


class PatronError(Exception):
    """Base class for patron-scoping and resolution errors."""


class PatronNotFoundError(PatronError):
    """No Koha patron matched the authenticated institutional identity."""


class AmbiguousPatronError(PatronError):
    """More than one Koha patron matched the institutional identity."""


class PatronMismatchError(PatronError):
    """The requested Koha resource does not belong to the authenticated patron."""


async def _patron_not_found_handler(request: Request, exc: PatronNotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={"error": "patron_not_found", "detail": "No matching Koha patron account was found"},
    )


async def _ambiguous_patron_handler(request: Request, exc: AmbiguousPatronError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"error": "ambiguous_patron", "detail": "Multiple Koha patron accounts match this identity"},
    )


async def _patron_mismatch_handler(request: Request, exc: PatronMismatchError) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"error": "patron_mismatch", "detail": "Resource does not belong to this patron"},
    )


def register_patron_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(PatronNotFoundError, _patron_not_found_handler)
    app.add_exception_handler(AmbiguousPatronError, _ambiguous_patron_handler)
    app.add_exception_handler(PatronMismatchError, _patron_mismatch_handler)
