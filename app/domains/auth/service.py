import logging
import secrets
from typing import Awaitable, Callable, TypeVar

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as _cache
from app.domains.auth.crypto import CredsEncryptionUnavailable, decrypt_password, encrypt_password
from app.domains.auth.errors import KohaAuthError, KohaSessionExpired
from app.domains.auth.koha_opac import (
    _koha_login,
    _koha_logout,
)
from app.domains.auth.tokens import (
    _hash_token,
    _now,
    _verify_token_hash,
    create_access_token,
    create_refresh_token,
    decode_token,
)
from app.domains.users.models import User
from app.domains.auth.google_oauth import extract_student_roll_no, verify_google_id_token

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public service functions
# ---------------------------------------------------------------------------

def _encrypted_creds(password: str, remember_me: bool, roll_no: str) -> bytes | None:
    if not remember_me:
        return None
    try:
        return encrypt_password(password)
    except CredsEncryptionUnavailable:
        logger.warning(
            "remember_me requested for %s but CREDS_ENCRYPTION_KEY is not configured -- skipping",
            roll_no,
        )
        return None

def _store_session(
    db: AsyncSession,
    user: User | None,
    *,
    koha_user_id: str,
    cgisessid: str,
    name: str,
    email: str | None,
    password_used: str,
    remember_me: bool,
    token_user_type: str,
    extra_fields: dict | None = None,
) -> tuple[User, str, str]:
    """
    Issue a fresh access+refresh pair and create/update the session row.
    The caller commits.

    ``extra_fields`` are applied on both the create and update paths
    (google_login uses them for the Google binding fields; legacy login
    passes none, preserving any existing binding).
    """
    jti = secrets.token_urlsafe(32)
    access_token = create_access_token(koha_user_id, name, token_user_type)
    refresh_token = create_refresh_token(koha_user_id, jti)
    refresh_hash = _hash_token(jti)
    creds_enc = _encrypted_creds(password_used, remember_me, koha_user_id)
    extra_fields = extra_fields or {}

    if user is None:
        user = User(
            roll_no=koha_user_id,
            cgisessid=cgisessid,
            name=name,
            email=email,
            refresh_token_hash=refresh_hash,
            # A fresh login starts a new token generation.
            prev_refresh_token_hash=None,
            creds_enc=creds_enc,
            **extra_fields,
        )
        db.add(user)
    else:
        user.cgisessid = cgisessid
        user.name = name
        user.email = email
        user.refresh_token_hash = refresh_hash
        user.prev_refresh_token_hash = None
        user.creds_enc = creds_enc
        for field, value in extra_fields.items():
            setattr(user, field, value)

    return user, access_token, refresh_token


async def login(roll_no: str, password: str, remember_me: bool, db: AsyncSession) -> tuple[str, str, User]:
    """
    Full login flow.

    1. Authenticate with Koha.
    2. Generate access + refresh tokens.
    3. Upsert the session into the DB (one active session per user).

    Returns (access_token, refresh_token, user).
    """
    try:
        cgisessid, account = await _koha_login(roll_no, password)
    except KohaAuthError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid roll number or password")

    # Update only session/profile fields. Replacing a whole row here would
    # accidentally clear an existing Google-subject binding on legacy login,
    # so no extra_fields are passed to the shared helper.
    result = await db.execute(select(User).where(User.roll_no == roll_no))
    user = result.scalar_one_or_none()

    user, access_token, refresh_token = _store_session(
        db,
        user,
        koha_user_id=roll_no,
        cgisessid=cgisessid,
        name=account.name,
        email=account.email,
        password_used=password,
        remember_me=remember_me,
        token_user_type=user.user_type if user else "student",
    )
    await db.commit()

    # The raw refresh token (not the hash) is what the client must store and send back.
    # We embed it inside the signed JWT so the client only handles one string.
    return access_token, refresh_token, user


async def google_login(
    id_token: str,
    emp_id: str | None,
    password: str | None,
    remember_me: bool,
    db: AsyncSession,
) -> tuple[str, str, User]:
    """Authenticate a verified NITC Google identity against Koha and bind it.

    Students with no supplied password are tried with any remembered
    Koha password (kept across logout when remember-me was
    enabled), or with their roll number as the Koha password if none
    is remembered. A ``password_required`` 401 tells the app to ask only for a password.
    Faculty must provide an employee ID and Koha password.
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
        if not emp_id or not emp_id.strip() or password is None:
            raise HTTPException(
                status_code=428,
                detail={"code": "faculty_credentials_required", "user_type": "faculty"},
            )
        koha_user_id = emp_id.strip()
        faculty_emp_id = koha_user_id

    # Pick the one Koha password to try: explicitly supplied >
    # remembered > roll-number default. Only students reach the last
    # two (faculty without a password raised above); if the chosen one
    # fails, the user is asked for their password -- no second guess.
    # The one load of this Koha ID's row: remembered-password candidate
    # below and binding checks after Koha login both use it.
    user_result = await db.execute(select(User).where(User.roll_no == koha_user_id))
    user = user_result.scalar_one_or_none()

    koha_password = password
    remembered_password: str | None = None
    if koha_password is None:  # user hasn't provided any password
        if user is not None and user.creds_enc:
            try:
                remembered_password = decrypt_password(user.creds_enc)
                koha_password = remembered_password
            except Exception:
                logger.warning(
                    "Could not decrypt remembered Koha password for %s; ignoring it",
                    koha_user_id, exc_info=True,
                )
                user.creds_enc = None # reset it because there's no point storing a password you couldn't decrypt
                await db.commit()

        # if the remembered password also failed, use the student_roll_no as default fallback
        if koha_password is None and student_roll_no:
            koha_password = student_roll_no

    try:
        cgisessid, account = await _koha_login(koha_user_id, koha_password)
    except KohaAuthError as exc:
        if remembered_password is not None and user is not None:
            # Remembered password no longer works (changed on Koha's
            # side): drop it so the next login doesn't retry it.
            user.creds_enc = None
            await db.commit()
        # Only this call site knows which detail the client needs; the
        # handler in errors.py renders it as a 401 either way.
        if student_roll_no and password is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "password_required", "user_type": "student"},
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_credentials", "user_type": user_type},
        ) from exc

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

    user, access_token, refresh_token = _store_session(
        db,
        user,
        koha_user_id=koha_user_id,
        cgisessid=cgisessid,
        name=account.name,
        email=email,
        password_used=koha_password,
        remember_me=remember_me,
        token_user_type=user_type,
        extra_fields={
            "emp_id": faculty_emp_id,
            "google_sub": google_sub,
            "is_google_verified": True,
            "user_type": user_type,
            "last_verified_at": _now(),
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
    if user.prev_refresh_token_hash and _verify_token_hash(jti, user.prev_refresh_token_hash):
        # The token we just rotated away came back: treat it as reuse and revoke the session.
        logger.warning("Refresh token reuse detected for roll_no=%s -- revoking session", roll_no)
        user.refresh_token_hash = _hash_token(secrets.token_urlsafe(32))
        user.prev_refresh_token_hash = None
        # Blank session marker: reauthenticate() must not resurrect the
        # Koha session from remembered credentials after revocation.
        user.cgisessid = ""
        await db.commit()
        
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token already used")

    # Neither the current nor the previous token: a stale token from an old
    # device or a client that lost a refresh race. Reject it without touching
    # the live session -- a mismatch here is not proof of theft.
    logger.info("Stale refresh token presented for roll_no=%s -- rejecting", roll_no)
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token expired or invalid")


async def logout(roll_no: str, db: AsyncSession) -> None:
    """
    Revoke the session in place, keeping the user row.

    Invalidate the Koha session, rotate the refresh
    token hash so no presented refresh token verifies again,
    and blank the cgisessid. The blank session is the marker that
    blocks reauthenticate() from silently resurrecting a Koha
    session from the remembered credentials mid-session, while the
    credentials themselves are intentionally kept (when remember-me
    was enabled) for the next interactive Google login, which tries
    them before prompting.
    """
    result = await db.execute(select(User).where(User.roll_no == roll_no))
    user = result.scalar_one_or_none()
    if user is None:
        return

    await _koha_logout(user.cgisessid)

    # Earlier the next 2 lines were absent. This meant users could call
    # the refresh token endpoint to mint a new access token. This way
    # they could read user information which have already been cached.
    
    # Now, clients cannot even refresh the token once logged out because
    # the condition to verify the token equivalence in `refresh()` would fail.
    user.refresh_token_hash = _hash_token(secrets.token_urlsafe(32))
    user.prev_refresh_token_hash = None
    
    # Blank = no live Koha session. creds_enc is deliberately kept so
    # the next interactive Google login can try it before prompting;
    # reauthenticate() refuses to use it while cgisessid is blank.
    user.cgisessid = ""

    await db.commit()

    # Clear the cache as well
    await _cache.delete(
        _cache.account_key(roll_no),
        _cache.charges_key(roll_no),
        _cache.borrowed_set_key(roll_no),
    )


# ---------------------------------------------------------------------------
# Remember-me: transparent re-authentication on stale Koha session
# ---------------------------------------------------------------------------

async def reauthenticate(user: User, db: AsyncSession) -> str:
    """
    Re-login to Koha using the user's stored encrypted credentials, used when
    their CGISESSID has gone stale. Updates the stored cgisessid + name + email.

    Raises KohaSessionExpired (rendered as 401 "Session expired, please
    log in again" by the handler in errors.py) if the user never enabled
    remember-me (no creds_enc), or if the session was revoked (logout /
    token reuse), marked by a blank cgisessid -- remembered credentials
    may then only be used at the next interactive login, never to
    silently resurrect the session mid-flight.
    """
    # If the user has no `CGISESSID` which means it got cleared out after logout() then just raise KohaSessionExpired
    if not user.cgisessid:
        raise KohaSessionExpired()

    # If there are no saved credentials, then raise KohaSessionExpired
    if user.creds_enc is None:
        raise KohaSessionExpired()

    password = decrypt_password(user.creds_enc)

    try:
        cgisessid, account = await _koha_login(user.roll_no, password)
    except KohaAuthError as exc:
        # Stored credentials no longer work (e.g. password changed on Koha's side).
        # Drop them so we don't keep retrying a doomed re-auth.
        user.creds_enc = None
        await db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired, please log in again") from exc

    user.cgisessid = cgisessid
    user.name = account.name
    user.email = account.email
    await db.commit()
    return cgisessid


_T = TypeVar("_T")


async def call_with_koha_retry(roll_no: str, db: AsyncSession, koha_call: Callable[[str], Awaitable[_T]]) -> _T:
    """
    Run a Koha-authenticated call, transparently re-authenticating once if it
    signals a stale session.

    `koha_call` receives the current cgisessid and should raise
    KohaSessionExpired if Koha's response indicates the session is no longer
    valid (e.g. it served the login page instead of the expected data).

    Usage (future user-domain endpoints):
        async def _fetch_checkouts(cgisessid: str) -> list[Checkout]:
            response = await client.get(..., cookies={"CGISESSID": cgisessid})
            if "login" in response.url.path:
                raise KohaSessionExpired()
            return parse(response)

        checkouts = await call_with_koha_retry(roll_no, db, _fetch_checkouts)
    """
    result = await db.execute(select(User).where(User.roll_no == roll_no))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")

    try:
        return await koha_call(user.cgisessid)
    except KohaSessionExpired:
        new_cgisessid = await reauthenticate(user, db)
        return await koha_call(new_cgisessid)
