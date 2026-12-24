from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.middleware import rate_limit as ratelimit
from app.core.config import settings
from app.core.database import get_db
from app.domains.auth import service
from app.domains.auth.schemas import (
    LoginRequest,
    LoginResponse,
    GoogleLoginRequest,
    LogoutResponse,
    RefreshRequest,
    RefreshResponse,
    UserInfo,
)
from app.domains.auth.dependencies import get_current_user

router = APIRouter(tags=["auth"])

DB = Annotated[AsyncSession, Depends(get_db)]


def _client_ip(request: Request) -> str:
    """First hop of X-Forwarded-For when behind a proxy, else the socket peer."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def login_rate_limit(request: Request) -> None:
    """Fixed-window per-IP limit on credential attempts.

    Counts every request to the login endpoints (success or failure), so a
    wrong password and a rate-limit rejection each consume one attempt.
    Returns 429 with Retry-After so clients can show a precise wait time.
    """
    allowed, retry_after = await ratelimit.hit(
        key=f"ratelimit:login:{_client_ip(request)}",
        limit=settings.LOGIN_RATE_LIMIT_ATTEMPTS,
        window=settings.LOGIN_RATE_LIMIT_WINDOW_SECONDS,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )

# If this is adjusted to `/auth/login` for the frontend,
# then the 'auth' can be added as prefix at the router variable itself
@router.post(
    "/login",
    response_model=LoginResponse,
    dependencies=[Depends(login_rate_limit)],
)
async def login(body: LoginRequest, db: DB):
    access_token, refresh_token, user = await service.login(
        roll_no=body.roll_no,
        password=body.password,
        remember_me=body.remember_me,
        db=db,
    )
    return LoginResponse(
        user=UserInfo(
            roll_no=user.roll_no,
            name=user.name,
            user_type=user.user_type,
            emp_id=user.emp_id,
            is_google_verified=user.is_google_verified,
        ),
        access_token=access_token,
        refresh_token=refresh_token,
    )


@router.post(
    "/auth/google/login",
    response_model=LoginResponse,
    dependencies=[Depends(login_rate_limit)],
)
async def google_login(body: GoogleLoginRequest, db: DB):
    """Verify NITC Google identity, authenticate against Koha, and link accounts."""
    access_token, refresh_token, user = await service.google_login(
        id_token=body.id_token,
        emp_id=body.emp_id,
        password=body.password,
        remember_me=body.remember_me,
        db=db,
    )
    return LoginResponse(
        user=UserInfo(
            roll_no=user.roll_no,
            name=user.name,
            user_type=user.user_type,
            emp_id=user.emp_id,
            is_google_verified=user.is_google_verified,
        ),
        access_token=access_token,
        refresh_token=refresh_token,
    )


@router.post("/auth/refresh", response_model=RefreshResponse)
async def refresh(body: RefreshRequest, db: DB):
    access_token, refresh_token = await service.refresh(
        refresh_token_str=body.refresh_token,
        db=db,
    )
    return RefreshResponse(access_token=access_token, refresh_token=refresh_token)


@router.post("/auth/logout", response_model=LogoutResponse)
async def logout(claims: Annotated[dict, Depends(get_current_user)], db: DB):
    await service.logout(roll_no=claims["sub"], db=db)
    return LogoutResponse()
