import asyncio
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, TypeVar
from urllib.parse import parse_qs, urlparse

import bcrypt
import httpx
import jwt
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.domains.auth.account_parser import (
    AccountPageData,
    HoldFormData,
    extract_csrf_token,
    is_login_page,
    parse_account_page,
    parse_charges_page,
    parse_hold_form,
)
from app.domains.auth.crypto import CredsEncryptionUnavailable, decrypt_password, encrypt_password
from app.domains.users.models import User
from app.domains.auth.google_oauth import extract_student_roll_no, verify_google_id_token

logger = logging.getLogger(__name__)

_KOHA_LOGIN_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-user.pl"


# ---------------------------------------------------------------------------
# Koha OPAC authentication
# ---------------------------------------------------------------------------

class KohaAuthError(Exception):
    """Raised when Koha rejects credentials. Never retried -- retrying a
    wrong password just hammers Koha for no benefit."""


class KohaSessionExpired(Exception):
    """
    Raised by Koha-authenticated calls (future user-domain endpoints: checkouts,
    renew, holds, fines) when the stored CGISESSID is no longer valid -- e.g.
    Koha returned its login page instead of the expected data.

    call_with_koha_retry() catches this, re-authenticates using stored
    "remember me" credentials if available, and retries once.
    """


def _login_payload(roll_no: str, password: str, csrf_token: str | None) -> dict[str, str]:
    """
    Build the form fields Koha's OPAC login accepts.

    Koha renamed the fields in 24.05 (`userid` -> `login_userid`, `password`
    -> `login_password`) and 25.11 introduced `login_op=cud-login`, which
    C4::Auth requires before it stops blanking the credentials out of the
    query before authentication. `op=cud-login` is sent as well because
    24.05/24.11 read that name instead. Both spellings go out so one build
    works against old and new OPACs -- Koha ignores the fields it doesn't
    know.

    `koha_login_context=opac` is what makes Koha answer a successful login
    with a 303 Post/Redirect/Get instead of re-rendering the account page
    with a 200, which is how login success is detected.

    The CSRF token is only included when the page provided one; older OPACs
    have no token and reject unknown fields only in the sense of ignoring
    them.
    """
    payload = {
        # Koha >= 24.05
        "login_userid": roll_no,
        "login_password": password,
        # Koha <= 23.11
        "userid": roll_no,
        "password": password,
        # 25.11+ (login_op) and 24.05/24.11 (op) guard the credentials
        "login_op": "cud-login",
        "op": "cud-login",
        "koha_login_context": "opac",
    }
    if csrf_token:
        payload["csrf_token"] = csrf_token
    return payload


async def _koha_login(roll_no: str, password: str) -> tuple[str, AccountPageData]:
    """
    POST credentials to Koha's OPAC login form.

    Koha returns HTTP 303 on success (Post/Redirect/Get back to the account
    page) and HTTP 200 on failure (renders the login form again). This is a
    web-app convention, not a REST convention.

    The form is fetched first because Koha >= 24.05 requires a session-bound
    CSRF token on the POST: without it Koha answers 403 before ever looking
    at the credentials.

    Retries up to MAX_KOHA_LOGIN_RETRIES times on transient failures only:
    connection errors, timeouts, an unaccepted CSRF token, and 5xx responses.
    A 200 (wrong credentials) is a definitive answer and is never retried.

    Returns (cgisessid, AccountPageData).
    Raises KohaAuthError on invalid credentials.
    Raises HTTPException(502) if Koha is unreachable after all retries.
    """
    last_error: Exception | None = None

    for attempt in range(1, settings.MAX_KOHA_LOGIN_RETRIES + 1):
        try:
            async with httpx.AsyncClient(
                follow_redirects=False, timeout=settings.KOHA_LOGIN_TIMEOUT_SECONDS
            ) as client:
                form = await client.get(_KOHA_LOGIN_URL)
                payload = _login_payload(roll_no, password, extract_csrf_token(form.text))
                response = await client.post(_KOHA_LOGIN_URL, data=payload)

                if response.status_code == 403:
                    # Koha rejected the CSRF token (expired, or issued for a
                    # different session). Refresh session + token once and try
                    # again before treating it as a failure.
                    logger.info(
                        "Koha refused the login CSRF token for %s; retrying with a fresh one",
                        roll_no,
                    )
                    form = await client.get(_KOHA_LOGIN_URL)
                    payload = _login_payload(roll_no, password, extract_csrf_token(form.text))
                    response = await client.post(_KOHA_LOGIN_URL, data=payload)

                status_code = response.status_code
                served_login_form = is_login_page(response.text)

                if served_login_form and status_code in (200, 401):
                    raise KohaAuthError("Invalid credentials")

                succeeded = status_code in (301, 302, 303, 307, 308) or (
                    status_code == 200 and not served_login_form
                )
                if not succeeded:
                    raise httpx.HTTPStatusError(
                        f"Koha server error: {status_code}",
                        request=response.request,
                        response=response,
                    )

                cgisessid = response.cookies.get("CGISESSID") or client.cookies.get("CGISESSID")
                if not cgisessid:
                    logger.error(
                        "Koha login for %s returned %s but no CGISESSID cookie",
                        roll_no, status_code,
                    )
                    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Koha session error")

            async with httpx.AsyncClient(timeout=10) as client:
                account_response = await client.get(
                    _KOHA_LOGIN_URL,
                    cookies={"CGISESSID": cgisessid},
                )
            if is_login_page(account_response.text):
                # Credentials were accepted but the session did not stick --
                # storing it would silently break every later Koha call.
                logger.error(
                    "Koha login for %s succeeded but the session was rejected on the account page",
                    roll_no,
                )
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Koha session error")

            account_data = parse_account_page(account_response.text, roll_no)
            return cgisessid, account_data

        except KohaAuthError:
            raise
        except HTTPException:
            raise  # CGISESSID missing is not transient
        except (httpx.ConnectError, httpx.TimeoutException, httpx.HTTPStatusError) as exc:
            last_error = exc
            logger.warning(
                "Koha login attempt %d/%d for %s failed: %s",
                attempt, settings.MAX_KOHA_LOGIN_RETRIES, roll_no, exc,
            )
            if attempt < settings.MAX_KOHA_LOGIN_RETRIES:
                await asyncio.sleep(2 ** (attempt - 1))  # 1s, 2s, 4s...
                continue
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Koha is unreachable") from exc

    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="Koha is unreachable") from last_error


async def fetch_and_parse_account_page(cgisessid: str, roll_no: str) -> AccountPageData:
    """
    GET the authenticated Koha OPAC user page and parse all user data.
    Returns AccountPageData with name, email, checkouts, fines, etc.

    Raises KohaSessionExpired when Koha returns the login page instead of
    account data (stale CGISESSID). call_with_koha_retry() catches this and
    transparently re-authenticates before retrying.
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                _KOHA_LOGIN_URL,
                cookies={"CGISESSID": cgisessid},
            )
        if is_login_page(response.text):
            raise KohaSessionExpired()
        return parse_account_page(response.text, roll_no)
    except KohaSessionExpired:
        raise
    except Exception:
        logger.warning(
            "Could not fetch or parse account page from Koha for roll_no=%s",
            roll_no, exc_info=True,
        )
        return AccountPageData(name=roll_no)


async def fetch_and_parse_charges_page(cgisessid: str, roll_no: str) -> AccountPageData:
    """
    GET the authenticated Koha OPAC charges page (opac-account.pl)
    and parse fine/charge data.
    Returns AccountPageData with outstanding_fine and fine_history populated.

    Raises KohaSessionExpired when Koha returns the login page instead of
    account data (stale CGISESSID). call_with_koha_retry() catches this and
    transparently re-authenticates before retrying.
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                _KOHA_CHARGES_URL,
                cookies={"CGISESSID": cgisessid},
            )
        if is_login_page(response.text):
            raise KohaSessionExpired()
        return parse_charges_page(response.text, roll_no)
    except KohaSessionExpired:
        raise
    except Exception:
        logger.warning(
            "Could not fetch or parse charges page from Koha for roll_no=%s",
            roll_no, exc_info=True,
        )
        return AccountPageData(name=roll_no, outstanding_fine=0.0, fine_history=[])


_KOHA_RESERVE_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-reserve.pl"


async def fetch_and_parse_hold_form(cgisessid: str, roll_no: str, biblio_id: int) -> HoldFormData:
    """
    GET Koha's "place a hold" form for one biblio record (opac-reserve.pl).
    Returns the csrf_token and pickup branches needed to submit place_hold().

    Raises KohaSessionExpired when Koha returns the login page instead of the
    hold form (stale CGISESSID). call_with_koha_retry() catches this and
    transparently re-authenticates before retrying.
    """
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(
            _KOHA_RESERVE_URL,
            params={"biblionumber": biblio_id},
            cookies={"CGISESSID": cgisessid},
        )
    if is_login_page(response.text):
        raise KohaSessionExpired()
    return parse_hold_form(response.text, roll_no, biblio_id)


async def place_hold(cgisessid: str, roll_no: str, biblio_id: int, branch_code: str) -> tuple[bool, str]:
    """
    Submit a hold through Koha's OPAC. Modern instances use the CSRF-protected
    cud-place_reserve operation; older instances use the native reserve form.

    Koha's CSRF middleware ties the token to the session and (per upstream
    source) doesn't promise it survives across requests, so this re-fetches
    the form immediately before submitting rather than trusting a token the
    client cached from an earlier GET.

    Raises KohaSessionExpired -- same contract as fetch_and_parse_hold_form.
    Returns (success, message).
    """
    form = await fetch_and_parse_hold_form(cgisessid, roll_no, biblio_id)
    if not form.holdable:
        reason = form.unavailable_reason or "This item is not currently available for holds."
        return False, reason

    if branch_code not in {b.code for b in form.branches}:
        branch_code = next(
            (b.code for b in form.branches if b.is_default),
            form.branches[0].code,
        )

    if form.csrf_token:
        payload = {
            "op": "cud-place_reserve",
            "csrf_token": form.csrf_token,
            "biblionumbers": str(biblio_id),
            "single_bib": str(biblio_id),
            "reserve_mode": "single",
            "branch": branch_code,
        }
    else:
        # Older Koha OPACs expose the native reserve form without a CSRF token.
        # Preserve its fields and submit via the authenticated session cookie.
        payload = {
            "place_reserve": "1",
            "biblionumbers": str(biblio_id),
            "selecteditems": "",
            "reserve_mode": "single",
            "single_bib": str(biblio_id),
            "branch": branch_code,
            str(biblio_id): "any",
            f"reqtype_{biblio_id}": "Any",
            f"expiration_date_{biblio_id}": "",
        }

    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        response = await client.post(
            _KOHA_RESERVE_URL,
            data=payload,
            cookies={"CGISESSID": cgisessid},
        )

    if response.status_code == 200 and is_login_page(response.text):
        raise KohaSessionExpired()

    location = response.headers.get("location", "")
    if response.status_code in (302, 303) and "opac-user.pl" in location:
        if "failed_holds=" in location:
            logger.warning(
                "Hold failed for roll_no=%s biblio_id=%s: %s", roll_no, biblio_id, location,
            )
            return False, (
                "Hold request was declined. Possible reasons: you may already have a hold "
                "on this item, the item is not holdable at the selected branch, or you have "
                "reached the maximum number of holds allowed."
            )
        return True, "Hold placed successfully."

    logger.warning(
        "Unexpected response placing hold for roll_no=%s biblio_id=%s: status=%s location=%s",
        roll_no, biblio_id, response.status_code, location,
    )
    return False, "Could not place hold. Try the OPAC website."


_KOHA_MODREQUEST_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-modrequest.pl"
_KOHA_RENEW_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-renew.pl"


async def cancel_hold(cgisessid: str, roll_no: str, reserve_id: str) -> tuple[bool, str]:
    """
    Cancel an existing hold via Koha's OPAC, using a CSRF-protected request
    where supported and the authenticated legacy form otherwise.

    The cancel form's csrf_token is scoped to that specific hold row (see
    HoldItem docstring), so this re-fetches the patron's current holds list
    to get a fresh one rather than trusting anything the client cached.

    Raises KohaSessionExpired -- same contract as fetch_and_parse_account_page.
    Returns (success, message).
    """
    account = await fetch_and_parse_account_page(cgisessid, roll_no)
    hold = next((h for h in account.holds if h.reserve_id == reserve_id), None)
    if hold is None or (not hold.csrf_token and not hold.legacy_form):
        return False, "Could not find that hold. It may already be cancelled."

    payload = {
        "biblionumber": str(hold.biblio_id),
        "reserve_id": reserve_id,
    }
    if hold.csrf_token:
        payload.update({"op": "cud-cancel", "csrf_token": hold.csrf_token})

    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        response = await client.post(
            _KOHA_MODREQUEST_URL,
            data=payload,
            cookies={"CGISESSID": cgisessid},
        )

    if response.status_code == 200 and is_login_page(response.text):
        raise KohaSessionExpired()

    location = response.headers.get("location", "")
    if response.status_code in (302, 303) and "opac-user.pl" in location:
        return True, "Hold cancelled."

    logger.warning(
        "Unexpected response cancelling hold for roll_no=%s reserve_id=%s: status=%s location=%s",
        roll_no, reserve_id, response.status_code, location,
    )
    return False, "Could not cancel hold. Try the OPAC website."


async def renew_book(cgisessid: str, roll_no: str, issue_id: int) -> tuple[bool, str]:
    """
    Renew a checked-out item via Koha's OPAC using its modern CSRF operation
    or the legacy renew-selected form.

    Modern Koha identifies loans by issue_id and expects `issue`. Legacy Koha
    also accepts that field, plus the OPAC origin and borrower number.

    Re-fetches the account page for a fresh token or legacy form context.
    Raises KohaSessionExpired -- same contract as fetch_and_parse_account_page.
    Returns (success, message).
    """
    account = await fetch_and_parse_account_page(cgisessid, roll_no)
    csrf_token = account.renewal_csrf_token
    if csrf_token:
        payload = {
            "op": "cud-renew",
            "csrf_token": csrf_token,
            "issue": str(issue_id),
        }
    elif account.koha_patron_id:
        # Older Koha OPACs submit the native renewal form without a CSRF token.
        payload = {
            "issue": str(issue_id),
            "from": "opac_user",
            "borrowernumber": account.koha_patron_id,
        }
    else:
        return False, "Could not get renewal token from Koha. Try renewing on the OPAC website."

    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        response = await client.post(
            _KOHA_RENEW_URL,
            data=payload,
            cookies={"CGISESSID": cgisessid},
        )

    if response.status_code == 200 and is_login_page(response.text):
        raise KohaSessionExpired()

    location = response.headers.get("location", "")
    if response.status_code in (302, 303) and "opac-user.pl" in location:
        _RENEWAL_ERRORS: dict[str, str] = {
            "too_many_renewals": "You've used all your renewals for this item.",
            "cannot_renew_item_reserves": "This item can't be renewed because it's on hold for another patron.",
            "no_checkout": "This item doesn't appear to be checked out to you.",
            "too_many_renewals_for_patron": "You've reached the maximum number of renewals allowed.",
        }
        for key, message in _RENEWAL_ERRORS.items():
            if key in location:
                logger.warning(
                    "Renewal declined for roll_no=%s issue_id=%s: %s", roll_no, issue_id, key,
                )
                return False, message

        query = parse_qs(urlparse(location).query, keep_blank_values=True)
        has_error = any(
            any(value.strip() for value in query.get(key, []))
            for key in ("error", "renew_error", "failed")
        )
        if has_error:
            logger.warning(
                "Renewal declined for roll_no=%s issue_id=%s: %s", roll_no, issue_id, location,
            )
            return False, "Renewal was declined by the library. Check the OPAC website for details."

        return True, "Book renewed successfully."

    logger.warning(
        "Unexpected response renewing for roll_no=%s issue_id=%s: status=%s location=%s",
        roll_no, issue_id, response.status_code, location,
    )
    return False, "Could not renew. Try the OPAC website."


# ---------------------------------------------------------------------------
# JWT helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_access_token(roll_no: str, name: str, user_type: str = "student") -> str:
    payload = {
        "sub": roll_no,
        "name": name,
        "role": user_type,
        "user_type": user_type,
        "type": "access",
        "iat": _now(),
        "exp": _now() + timedelta(minutes=settings.ACCESS_TOKEN_TTL_MINUTES),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def create_refresh_token(roll_no: str, jti: str) -> str:
    """
    The `jti` (JWT ID) is a random token we generate, embed in the JWT, and hash
    for storage. On the next /auth/refresh call we extract `jti` from the decoded
    claims and bcrypt.checkpw it against the stored hash.

    This means the thing we're verifying is: did this specific device produce the
    token we last issued? The JWT signature already protects the jti from tampering.
    """
    payload = {
        "sub": roll_no,
        "type": "refresh",
        "jti": jti,
        "iat": _now(),
        "exp": _now() + timedelta(days=settings.REFRESH_TOKEN_TTL_DAYS),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_token(token: str) -> dict:
    """
    Decode and validate a JWT signature and expiry.
    Raises HTTPException 401 on any failure.

    We explicitly pass algorithms= to prevent algorithm confusion attacks
    (an attacker swapping "HS256" to "none" in the header).
    """
    try:
        return jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")


# ---------------------------------------------------------------------------
# bcrypt helpers
# ---------------------------------------------------------------------------

def _hash_token(raw_token: str) -> str:
    return bcrypt.hashpw(raw_token.encode(), bcrypt.gensalt()).decode()


def _verify_token_hash(raw_token: str, stored_hash: str) -> bool:
    return bcrypt.checkpw(raw_token.encode(), stored_hash.encode())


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

    name = account.name
    email = account.email

    # Update only session/profile fields. Replacing a whole row here would
    # accidentally clear an existing Google-subject binding on legacy login.
    result = await db.execute(select(User).where(User.roll_no == roll_no))
    user = result.scalar_one_or_none()

    jti = secrets.token_urlsafe(32)
    access_token = create_access_token(roll_no, name, user.user_type if user else "student")
    refresh_token = create_refresh_token(roll_no, jti)
    refresh_hash = _hash_token(jti)
    creds_enc = _encrypted_creds(password, remember_me, roll_no)

    if user is None:
        user = User(
            roll_no=roll_no,
            cgisessid=cgisessid,
            name=name,
            email=email,
            refresh_token_hash=refresh_hash,
            # A fresh login starts a new token generation: drop any reuse
            # evidence left over from the previous session.
            prev_refresh_token_hash=None,
            creds_enc=creds_enc,
        )
        db.add(user)
    else:
        user.cgisessid = cgisessid
        user.name = name
        user.email = email
        user.refresh_token_hash = refresh_hash
        user.prev_refresh_token_hash = None
        user.creds_enc = creds_enc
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

    Students are first tried with their roll number as the Koha password. A
    ``password_required`` 401 tells the app to ask only for a password. Faculty
    must provide an employee ID and Koha password.
    """
    claims = verify_google_id_token(id_token)
    google_sub = claims["sub"]
    email = claims["email"]
    student_roll_no = extract_student_roll_no(email)
    user_type = "student" if student_roll_no else "faculty"

    # Record every successful Google re-verification for already-linked users,
    # including a valid verification that is followed by a Koha credential prompt.
    linked_result = await db.execute(select(User).where(User.google_sub == google_sub))
    linked_user = linked_result.scalar_one_or_none()
    if linked_user is not None:
        linked_user.last_verified_at = _now()
        await db.commit()

    if student_roll_no:
        koha_user_id = student_roll_no
        koha_password = password if password is not None else student_roll_no
        faculty_emp_id = None
    else:
        if not emp_id or not emp_id.strip() or password is None:
            raise HTTPException(
                status_code=428,
                detail={"code": "faculty_credentials_required", "user_type": "faculty"},
            )
        koha_user_id = emp_id.strip()
        faculty_emp_id = koha_user_id
        koha_password = password

    try:
        cgisessid, account = await _koha_login(koha_user_id, koha_password)
    except KohaAuthError as exc:
        if student_roll_no and password is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "password_required", "user_type": "student"},
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_credentials", "user_type": user_type},
        ) from exc

    # Enforce both directions of the permanent 1:1 binding before writing:
    # Google sub -> one Koha identity, and institutional ID -> one Google sub.
    existing_result = await db.execute(select(User).where(User.roll_no == koha_user_id))
    user = existing_result.scalar_one_or_none()
    if linked_user is not None and linked_user.roll_no != koha_user_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Google account is already linked to a different institutional account",
        )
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

    jti = secrets.token_urlsafe(32)
    access_token = create_access_token(koha_user_id, account.name, user_type)
    refresh_token = create_refresh_token(koha_user_id, jti)
    refresh_hash = _hash_token(jti)
    creds_enc = _encrypted_creds(koha_password, remember_me, koha_user_id)

    if user is None:
        user = User(
            roll_no=koha_user_id,
            emp_id=faculty_emp_id,
            cgisessid=cgisessid,
            name=account.name,
            email=email,
            creds_enc=creds_enc,
            refresh_token_hash=refresh_hash,
            # A fresh sign-in starts a new token generation.
            prev_refresh_token_hash=None,
            google_sub=google_sub,
            is_google_verified=True,
            user_type=user_type,
            last_verified_at=_now(),
        )
        db.add(user)
    else:
        if user.user_type == "faculty" and user.emp_id not in (None, faculty_emp_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Employee ID does not match the linked institutional account",
            )
        user.emp_id = faculty_emp_id
        user.cgisessid = cgisessid
        user.name = account.name
        user.email = email
        user.creds_enc = creds_enc
        user.refresh_token_hash = refresh_hash
        user.prev_refresh_token_hash = None
        user.google_sub = google_sub
        user.is_google_verified = True
        user.user_type = user_type
        user.last_verified_at = _now()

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

    if user.prev_refresh_token_hash and _verify_token_hash(jti, user.prev_refresh_token_hash):
        # The token we just rotated away came back: treat it as reuse and
        # revoke the session. The user row itself must survive -- deleting it
        # here used to wipe the whole account (Google binding, remember-me
        # creds, Koha session) and, with a second stale client, produced an
        # infinite login -> 401 -> refresh -> delete loop.
        logger.warning("Refresh token reuse detected for roll_no=%s -- revoking session", roll_no)
        user.refresh_token_hash = _hash_token(secrets.token_urlsafe(32))
        user.prev_refresh_token_hash = None
        await db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token already used")

    # Neither the current nor the previous token: a stale token from an old
    # device or a client that lost a refresh race. Reject it without touching
    # the live session -- a mismatch here is not proof of theft.
    logger.info("Stale refresh token presented for roll_no=%s -- rejecting", roll_no)
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token expired or invalid")


_KOHA_CHARGES_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-account.pl"

_KOHA_LOGOUT_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-main.pl?logout.x=1"


async def _koha_logout(cgisessid: str) -> None:
    """Invalidate the CGISESSID on Koha's side."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.get(
                _KOHA_LOGOUT_URL,
                cookies={"CGISESSID": cgisessid},
            )
    except Exception:
        logger.warning("Failed to call Koha logout endpoint", exc_info=True)


async def logout(roll_no: str, db: AsyncSession) -> None:
    """Delete the user's session, invalidating all tokens immediately."""
    result = await db.execute(select(User).where(User.roll_no == roll_no))
    user = result.scalar_one_or_none()
    if user:
        await _koha_logout(user.cgisessid)
        await db.delete(user)
        await db.commit()


# ---------------------------------------------------------------------------
# Remember-me: transparent re-authentication on stale Koha session
# ---------------------------------------------------------------------------

async def reauthenticate(user: User, db: AsyncSession) -> str:
    """
    Re-login to Koha using the user's stored encrypted credentials, used when
    their CGISESSID has gone stale. Updates the stored cgisessid + name + email.

    Raises HTTPException(401) if the user never enabled remember-me (no
    creds_enc) -- the caller should surface this as "please log in again".
    """
    if user.creds_enc is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired, please log in again")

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
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session not found")

    try:
        return await koha_call(user.cgisessid)
    except KohaSessionExpired:
        new_cgisessid = await reauthenticate(user, db)
        return await koha_call(new_cgisessid)
