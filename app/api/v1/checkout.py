from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.domains.auth.dependencies import get_current_user
from app.domains.self_checkout.errors import SelfCheckoutError
from app.domains.self_checkout.schemas import SelfCheckoutSessionRequest

router = APIRouter(prefix="/app/self-checkout", tags=["self-checkout"])

DB = Annotated[AsyncSession, Depends(get_db)]


@router.post(
    "/sessions",
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {"description": "Invalid or expired QR payload"},
        403: {"description": "Kiosk or user is not eligible"},
        409: {"description": "Replayed QR payload or checkout limit reached"},
        501: {"description": "Session persistence is not implemented yet"},
    },
)
async def create_self_checkout_session(
    body: SelfCheckoutSessionRequest,
    claims: Annotated[dict, Depends(get_current_user)],
    db: DB,
):
    raise SelfCheckoutError(
        501,
        "session_creation_not_implemented",
        "Self-checkout session persistence is not implemented yet",
    )
