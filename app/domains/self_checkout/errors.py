"""Self-checkout domain errors and their FastAPI handler.

The response shape matches ``app.shared.schemas.ErrorResponse``:
``{"error": "<machine code>", "detail": "<human message>"}``.
"""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ExceptionHandler

__all__ = [
    "SelfCheckoutError",
    "register_self_checkout_error_handlers",
]


class SelfCheckoutError(Exception):
    """A self-checkout request failed for a known, client-visible reason."""

    def __init__(self, status_code: int, code: str, detail: Any) -> None:
        self.status_code = status_code
        self.code = code
        self.detail = detail
        super().__init__(detail)


async def _self_checkout_error_handler(
    request: Request, exc: SelfCheckoutError
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": exc.detail},
    )


def register_self_checkout_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(SelfCheckoutError, _self_checkout_error_handler)
