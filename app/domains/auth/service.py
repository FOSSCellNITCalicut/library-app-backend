import logging
import secrets

import httpx
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as _cache
from app.domains.auth.google_oauth import extract_student_roll_no, verify_google_id_token
from app.domains.auth.tokens import (
    _hash_token,
    _now,
    _verify_token_hash,
    create_access_token,
    create_refresh_token,
    decode_token,
)
from app.domains.patrons.errors import PatronError
from app.domains.patrons.service import resolve_patron
from app.domains.users.models import User
from app.integrations.koha.errors import KohaApiError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public service functions
# ---------------------------------------------------------------------------

def _store_session(
    db: AsyncSession,
    user: User | None,
    *,
    koha_user_id: str,
    name: str,
    email: str | None,
    token_user_type: str,
    extra_fields: dict | None = None,
) -> tuple[User, str, str]:
    """
    Issue a fresh access+refresh pair and create/update the session row.
    The caller commits.

    ``extra_fields`` are applied on both the create and update paths
    (google_login uses them for the Google binding fields).
    """
    jti = secrets.token_urlsafe(32)
    access_token = create_access_token(koha_user_id, name, token_user_type)
    refresh_token = create_refresh_token(koha_user_id, jti)
    refresh_hash = _hash_token(jti)
    extra_fields = extra_fields or {}

    if user is None:
        user = User(
            roll_no=koha_user_id,
            name=name,
            email=email,
            refresh_token_hash=refresh_hash,
            # A fresh login starts a new token generation.
            prev_refresh_token_hash=None,
            **extra_fields,
        )
        db.add(user)
    else:
        user.name = name
        user.email = email
        user.refresh_token_hash = refresh_hash
        user.prev_refresh_token_hash = None
        for field, value in extra_fields.items():
            setattr(user, field, value)

    return user, access_token, refresh_token


async def _link_koha_patron(user: User, db: AsyncSession) -> None:
    """Best-effort resolution of the user's Koha ``patron_id``.

    Login must not fail because Koha is unreachable: the id is resolved
    lazily on the first patron-scoped call when this lookup is skipped.
    """
    try:
        await resolve_patron(user.roll_no, db)
    except (PatronError, KohaApiError, httpx.HTTPError, RuntimeError) as exc:
        logger.warning(
            "Could not resolve Koha patron during login (error_type=%s)",
            type(exc).__name__,
        )


async def google_login(
    id_token: str,
    emp_id: str | None,
    db: AsyncSession,
) -> tuple[str, str, User]:
    """Authenticate a verified NITC Google identity and bind it to an account.

    Google is the only identity provider: no Koha password is asked for or
    stored. Students are identified by the roll number embedded in their
    NITC Google address; faculty must supply an employee ID so their Koha
    patron can be found. The Koha patron is linked server-side from that
    institutional identity -- never from a client-supplied patron id.
    """
    claims = verify_google_id_token(id_token)
    google_sub = claims["sub"]
    email = claims["email"]
    student_roll_no = extract_student_roll_no(email)
    user_type = "student" if student_roll_no else "faculty"

    if student_roll_no:
        koha_user_id = student_roll_no
        faculty_emp_id = None
    else:
        if not emp_id or not emp_id.strip():
            raise HTTPException(
                status_code=428,
                detail={"code": "faculty_credentials_required", "user_type": "faculty"},
            )
        koha_user_id = emp_id.strip()
        faculty_emp_id = koha_user_id

    # The one load of this Koha ID's row: binding checks below and the
    # in-place session update both use it.
    user_result = await db.execute(select(User).where(User.roll_no == koha_user_id))
    user = user_result.scalar_one_or_none()

    # Enforce the 1:1 binding before writing: this Koha ID must not
    # already belong to a different Google account. (The reverse --
    # this Google sub bound to a different Koha ID -- is caught by the
    # unique google_sub index at commit below.)
    if user is not None and user.google_sub not in (None, google_sub):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This institutional account is already linked to another Google account",
        )
    if user is not None and user.user_type != user_type:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Institutional account type does not match the verified email",
        )
    if user is not None and user.user_type == "faculty" and user.emp_id not in (None, faculty_emp_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Employee ID does not match the linked institutional account",
        )

    # Google's display name when it provides one, else the name already on
    # the row, else the institutional id itself so the JWT is never blank.
    display_name = (
        str(claims.get("name") or "").strip()
        or (user.name if user is not None else "")
        or koha_user_id
    )

    user, access_token, refresh_token = _store_session(
        db,
        user,
        koha_user_id=koha_user_id,
        name=display_name,
        email=email,
        token_user_type=user_type,
        extra_fields={
            "emp_id": faculty_emp_id,
            "google_sub": google_sub,
            "user_type": user_type,
            "last_login_at": _now(),
        },
    )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Google or institutional identity is already linked to another account",
        ) from exc

    await _link_koha_patron(user, db)

    return access_token, refresh_token, user


async def refresh(refresh_token_str: str, db: AsyncSession) -> tuple[str, str]:
    """
    Token rotation.

    1. Validate JWT signature + expiry.
    2. Verify the token is the one currently on record (hash comparison).
    3. If the token rotated away on the last refresh is resubmitted, revoke
       the session (reuse detection) -- but keep the user row.
    4. Issue new access + refresh tokens atomically.

    Returns (new_access_token, new_refresh_token).
    """
    claims = decode_token(refresh_token_str)
    if claims.get("type") != "refresh":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not a refresh token")

    roll_no = claims["sub"]

    # Lock the row to make token rotation atomic under concurrent requests.
    result = await db.execute(
        select(User).where(User.roll_no == roll_no).with_for_update()
    )
    user = result.scalar_one_or_none()

    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session not found")

    jti = claims.get("jti")
    if not jti:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token format")

    if _verify_token_hash(jti, user.refresh_token_hash):
        # Current token -- rotate it, remembering the outgoing hash for one
        # generation so a replay of it can be recognised as reuse.
        new_jti = secrets.token_urlsafe(32)
        new_access_token = create_access_token(roll_no, user.name, user.user_type)
        new_refresh_token = create_refresh_token(roll_no, new_jti)

        user.prev_refresh_token_hash = user.refresh_token_hash
        user.refresh_token_hash = _hash_token(new_jti)
        await db.commit()

        return new_access_token, new_refresh_token

    # NOTE: Only evaluates to true in cases of access token hijacking
    # This would instantly revoke user sessions from all devices since because 
    # this backend application only stores one active session per user row.
    if user.prev_refresh_token_hash and _verify_token_hash(jti, user.prev_refresh_token_hash):
        # The token we just rotated away came back: treat it as reuse and revoke the session.
        logger.warning("Refresh token reuse detected -- revoking session")
        user.refresh_token_hash = _hash_token(secrets.token_urlsafe(32))
        user.prev_refresh_token_hash = None
        await db.commit()

        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token already used")

    # Neither the current nor the previous token: a stale token from an old
    # device or a client that lost a refresh race. Reject it without touching
    # the live session -- a mismatch here is not proof of theft.
    logger.info("Stale refresh token presented -- rejecting")
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token expired or invalid")


async def logout(roll_no: str, db: AsyncSession) -> None:
    """
    Revoke the session in place, keeping the user row.

    Rotate the refresh token hash so no presented refresh token verifies
    again. There is no Koha session to invalidate: Koha is reached with a
    server-held OAuth token and the app's own JWT is all the client holds.
    """
    result = await db.execute(select(User).where(User.roll_no == roll_no))
    user = result.scalar_one_or_none()
    if user is None:
        return

    # Earlier the next 2 lines were absent. This meant users could call
    # the refresh token endpoint to mint a new access token. This way
    # they could read user information which have already been cached.
    
    # Now, clients cannot even refresh the token once logged out because
    # the condition to verify the token equivalence in `refresh()` would fail.
    user.refresh_token_hash = _hash_token(secrets.token_urlsafe(32))
    user.prev_refresh_token_hash = None

    await db.commit()

    # Clear the cache as well
    await _cache.delete(
        _cache.account_key(roll_no),
        _cache.charges_key(roll_no),
        _cache.borrowed_set_key(roll_no),
    )
