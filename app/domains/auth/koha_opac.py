"""Koha OPAC client: patron login and patron actions over HTML forms.

This is the browser-like, CGISESSID-based integration (as opposed to the
staff OAuth REST client in app/integrations/koha/client.py). Moved
verbatim from service.py; behaviour is unchanged.
"""

import asyncio
import logging
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import HTTPException, status

from app.core.config import settings
from app.domains.auth.account_parser import (
    PatronAccount,
    HoldFormData,
    extract_csrf_token,
    is_login_page,
    parse_account_page,
    parse_charges_page,
    parse_hold_form,
)
from app.domains.auth.errors import KohaAuthError, KohaSessionExpired

logger = logging.getLogger(__name__)

_KOHA_LOGIN_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-user.pl"
_KOHA_LOGOUT_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-main.pl?logout.x=1"
_KOHA_CHARGES_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-account.pl"
_KOHA_RESERVE_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-reserve.pl"
_KOHA_MODREQUEST_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-modrequest.pl"
_KOHA_RENEW_URL = f"{settings.KOHA_OPAC_URL}/cgi-bin/koha/opac-renew.pl"


# ---------------------------------------------------------------------------
# Koha OPAC authentication
# ---------------------------------------------------------------------------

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

async def _koha_login(roll_no: str, password: str) -> tuple[str, PatronAccount]:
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

    Returns (cgisessid, PatronAccount).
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
                    raise KohaAuthError()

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

async def _get_opac_page(url: str, cgisessid: str, roll_no: str) -> httpx.Response:
    """GET a Koha OPAC page, raising on failure instead of returning empty data.

    Raises KohaSessionExpired when Koha serves the login page (stale
    CGISESSID) and HTTPException(502) when Koha is unreachable or returns an
    unexpected status.
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(url, cookies={"CGISESSID": cgisessid})
    except httpx.HTTPError as exc:
        logger.warning(
            "Could not fetch %s from Koha for roll_no=%s", url, roll_no, exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="Koha is unreachable"
        ) from exc

    if is_login_page(response.text):
        raise KohaSessionExpired()

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "Koha returned %s for %s (roll_no=%s)",
            response.status_code, url, roll_no, exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="Koha request failed"
        ) from exc

    return response


async def get_patron_account(cgisessid: str, roll_no: str) -> PatronAccount:
    """
    GET the authenticated Koha OPAC user page and parse all user data.
    Returns PatronAccount with name, email, checkouts, fines, etc.

    Raises KohaSessionExpired when Koha returns the login page instead of
    account data (stale CGISESSID). call_with_koha_retry() catches this and
    transparently re-authenticates before retrying.
    
    Raises HTTPException(502) if Koha is unreachable or returns an error.
    """
    response = await _get_opac_page(_KOHA_LOGIN_URL, cgisessid, roll_no)
    return parse_account_page(response.text, roll_no)

async def get_patron_charges(cgisessid: str, roll_no: str) -> PatronAccount:
    """
    GET the authenticated Koha OPAC charges page (opac-account.pl)
    and parse fine/charge data.
    Returns PatronAccount with outstanding_fine and fine_history populated.

    Raises KohaSessionExpired when Koha returns the login page instead of
    account data (stale CGISESSID). call_with_koha_retry() catches this and
    transparently re-authenticates before retrying.
    
    Raises HTTPException(502) if Koha is unreachable or returns an error.
    """
    response = await _get_opac_page(_KOHA_CHARGES_URL, cgisessid, roll_no)
    return parse_charges_page(response.text, roll_no)

async def get_hold_form(cgisessid: str, roll_no: str, biblio_id: int) -> HoldFormData:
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

    Raises KohaSessionExpired -- same contract as get_hold_form.
    Returns (success, message).
    """
    form = await get_hold_form(cgisessid, roll_no, biblio_id)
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

async def cancel_hold(cgisessid: str, roll_no: str, reserve_id: str) -> tuple[bool, str]:
    """
    Cancel an existing hold via Koha's OPAC, using a CSRF-protected request
    where supported and the authenticated legacy form otherwise.

    The cancel form's csrf_token is scoped to that specific hold row (see
    HoldItem docstring), so this re-fetches the patron's current holds list
    to get a fresh one rather than trusting anything the client cached.

    Raises KohaSessionExpired -- same contract as get_patron_account.
    Returns (success, message).
    """
    account = await get_patron_account(cgisessid, roll_no)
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
    Raises KohaSessionExpired -- same contract as get_patron_account.
    Returns (success, message).
    """
    account = await get_patron_account(cgisessid, roll_no)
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

async def _koha_logout(cgisessid: str) -> None:
    """Invalidate the `CGISESSID` on Koha's side."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.get(
                _KOHA_LOGOUT_URL,
                cookies={"CGISESSID": cgisessid},
            )
    except Exception:
        logger.warning("Failed to call Koha logout endpoint", exc_info=True)
