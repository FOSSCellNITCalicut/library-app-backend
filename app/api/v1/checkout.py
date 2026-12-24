from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.domains.auth.dependencies import get_current_user
from app.domains.self_checkout import service
from app.domains.self_checkout.schemas import (
    LoanInformation,
    SelfCheckoutSessionRequest,
    SelfCheckoutSessionResponse,
)

router = APIRouter(prefix="/app/self-checkout", tags=["self-checkout"])

DB = Annotated[AsyncSession, Depends(get_db)]


@router.post(
    "/sessions",
    response_model=SelfCheckoutSessionResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {"description": "Invalid or expired QR payload, or unknown/unsynced book identifier"},
        401: {"description": "Unauthenticated or expired identity verification"},
        403: {"description": "Kiosk or user is not eligible"},
        409: {"description": "Replayed QR payload or checkout limit reached"},
        502: {"description": "Koha API communication failure"},
    },
)
async def create_self_checkout_session(
    body: SelfCheckoutSessionRequest,
    claims: Annotated[dict, Depends(get_current_user)],
    db: DB,
):
    created = await service.create_self_checkout_session(
        payload=body.qr_payload,
        user_id=claims["sub"],
        db=db,
    )

    return SelfCheckoutSessionResponse(
        session_id=created.session.session_id,
        status=created.session.status,
        books=created.books,
        loan_information=LoanInformation(
            maximum_loans=created.maximum_loans,
            current_loans=created.current_loans,
            available_capacity=created.available_capacity,
        ),
        created_at=created.session.created_at,
        expires_at=created.session.expires_at,
    )
