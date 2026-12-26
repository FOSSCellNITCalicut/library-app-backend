import asyncio
import logging
import time

import httpx

from app.core.config import settings
from app.integrations.koha.errors import (
    KohaApiError,
    KohaError,
    KohaServerError,
    koha_api_error,
)
from app.integrations.koha.urls import KohaEndpoints, KohaURLs


logger = logging.getLogger(__name__)

__all__ = ["KohaClient", "KohaError", "KohaServerError", "KohaApiError", "koha_client"]


class KohaClient:
    def __init__(self):
        self.urls = KohaURLs(settings.KOHA_BASE_URL)
        self.client = httpx.AsyncClient(timeout=30)

        # OAuth2 client-credentials token cache (Koha issues 1-hour tokens).
        self._access_token: str | None = None
        self._expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self.client.aclose()

    # ------------------------------------------------------------------
    # OAuth2 (client credentials grant)
    # ------------------------------------------------------------------
    @property
    def oauth_configured(self) -> bool:
        return bool(
            settings.KOHA_OAUTH_CLIENT_ID and settings.KOHA_OAUTH_CLIENT_SECRET
        )

    async def _get_access_token(self) -> str | None:
        """Return a valid access token, fetching a new one if needed.

        Returns None when no client id/secret is configured (anonymous access
        still works as long as Koha's RESTPublicAnonymousRequests is enabled).
        
        Raises RuntimeError if a configured OAuth token cannot be obtained.
        """
        # When fail-fast is considered from config.py for CLIENT_ID and SECRET,
        # what's the need to check here again? Anyway don't you think it should raise
        # error instead of just returning `None`? Returning `None` would unnecessarily
        # fail without us able to identify the root cause.
        if not self.oauth_configured:
            return None

        skew = settings.KOHA_OAUTH_CLOCK_SKEW_SECONDS
        if self._access_token and time.monotonic() < self._expires_at - skew:
            return self._access_token
        
        # Obviously prevents multiple concurrent requests
        # from hitting the KOHA API simultaneously.
        async with self._token_lock:
            # Another coroutine may have refreshed while the current thread waited on the lock
            if self._access_token and time.monotonic() < self._expires_at - skew:
                return self._access_token

            token_url = self.urls.api(KohaEndpoints.OAUTH_TOKEN)
            try:
                response = await self.client.post(
                    token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": settings.KOHA_OAUTH_CLIENT_ID,
                        "client_secret": settings.KOHA_OAUTH_CLIENT_SECRET,
                    },
                    timeout=settings.KOHA_OAUTH_TIMEOUT_SECONDS,
                )
                response.raise_for_status()
                payload = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning(
                    "Could not fetch a Koha OAuth2 access token from %s: %s",
                    token_url,
                    exc,
                )

                # If Koha Service is unavailable, we cannot return potentially expired access token again to the caller
                raise RuntimeError("Failed to obtain Koha access token") from exc

            # Is this defensive approach needed?
            # I mean Koha's API will be fixed for this version we're building right?
            token = payload.get("access_token")
            if not token:
                logger.warning(
                    "Koha OAuth2 token response contained no access_token: %s",
                    sorted(payload),
                )
                raise RuntimeError("Koha OAuth response contained no access_token")

            self._access_token = token
            self._expires_at = time.monotonic() + float(payload.get("expires_in", 3600))
            return token

    def _invalidate_token(self, failed_token: str):
        if self._access_token == failed_token:
            self._access_token = None
            self._expires_at = 0.0

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Send an OAuth-authenticated request, refreshing once on 401."""
        if not self.oauth_configured:
            raise RuntimeError("Koha OAuth credentials are not configured")

        headers = dict(kwargs.pop("headers", None) or {})

        token = await self._get_access_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        response = await self.client.request(method, path, headers=headers, **kwargs)

        if response.status_code == 401 and token:
            logger.info("Koha rejected the OAuth2 token (401); refreshing %s", path)
            self._invalidate_token(token)
            new_token = await self._get_access_token()
            if new_token:
                headers["Authorization"] = f"Bearer {new_token}"
                response = await self.client.request(method, path, headers=headers, **kwargs)

        return response

    async def _get(self, path: str, **kwargs) -> httpx.Response:
        return await self._request("GET", path, **kwargs)

    async def _post(self, path: str, json=None, **kwargs) -> httpx.Response:
        if json is not None:
            kwargs["json"] = json
        return await self._request("POST", path, **kwargs)

    async def _delete(self, path: str, **kwargs) -> httpx.Response:
        return await self._request("DELETE", path, **kwargs)

    def _checked(self, response: httpx.Response, action: str) -> httpx.Response:
        if response.status_code >= 400:
            raise koha_api_error(response, action)
        return response

    async def get_items(self, page: int):
        """
        Fetches a page of items from Koha. This is processed by AvailabilityWorker.
        Returns the parsed JSON list on success.
        Raises KohaServerError on 5xx.
        Raises httpx.HTTPStatusError on other non-2xx responses.
        """
        try:
            response = await self._get(
                self.urls.api(KohaEndpoints.ITEMS),
                params={
                    "_page": page,
                    "_per_page": settings.ITEMS_PER_PAGE,
                },
            )
            response.raise_for_status()

        except httpx.HTTPStatusError as e:
            if e.response.status_code >= 500:
                raise KohaServerError(f"Koha /items returned {e.response.status_code} on page {page}") from e

            raise

        return response.json()

    async def get_availability(self, biblio_id: int):
        """
        Use when clicking "Check Live Availability" on the frontend. Returns the
        live availability status instead of cached status from database.
        """
        try:
            response = await self._get(
                self.urls.api(KohaEndpoints.BIBLIO_ITEMS, biblio_id=biblio_id),
                timeout=settings.KOHA_AVAILABILITY_TIMEOUT_SECONDS,
            )
            response.raise_for_status()

        except httpx.TimeoutException:
            logger.warning("Timeout fetching live availability for biblio_id=%s", biblio_id)
            return None

        except httpx.HTTPStatusError as e:
            logger.warning(
                "HTTP %s fetching live availability for biblio_id=%s",
                e.response.status_code,
                biblio_id,
            )
            return None

        return response.json()

    async def get_metadata(self, biblio_id: int):
        """
        Returns data in MARC format for the given biblio_id. Must be converted
        to a dict before being stored in the database.
        """
        try:
            response = await self._get(
                self.urls.api(KohaEndpoints.BIBLIO, biblio_id=biblio_id),
                headers={"Accept": "application/marc-in-json"},
            )
            response.raise_for_status()

        except httpx.HTTPStatusError as e:
            logger.warning(
                "HTTP %s fetching metadata for biblio_id=%s",
                e.response.status_code,
                biblio_id,
            )
            return None

        return response.json()

    async def checkout(self, patron_id: int, external_id: str, library: str):
        """Check out an item to a patron through Koha."""
        try:
            response =  await self._post(
                self.urls.api(KohaEndpoints.CHECKOUTS),
                json={
                    "patron_id": patron_id,
                    "external_id": external_id,
                },
                headers={
                    "x-koha-library": library,
                },
            )

            response.raise_for_status()
        
        except httpx.HTTPStatusError as e:
            logger.warning(
                "HTTP %s Couldn't checkout book with external_id=%s",
                e.response.status_code,
                external_id,
            )
            return None

        return response.json()

    async def checkin(self, external_id: str, library: str):
        try:
            response =  await self._post(
                self.urls.api(KohaEndpoints.CHECKINS),
                json={
                    "external_id": external_id,
                },
                headers={
                    "x-koha-library": library,
                },
            )

            response.raise_for_status()
        
        except httpx.HTTPStatusError as e:
            logger.warning(
                "HTTP %s Couldn't checkin book with external_id=%s",
                e.response.status_code,
                external_id,
            )
            return None

        return response.json()

    async def get_patron_by_userid(self, userid: str) -> list[dict]:
        response = self._checked(
            await self._get(
                self.urls.api(KohaEndpoints.PATRONS),
                params={"userid": userid, "_match": "exact"},
            ),
            "patron lookup by userid",
        )
        return response.json()

    async def get_patron_by_cardnumber(self, cardnumber: str) -> list[dict]:
        response = self._checked(
            await self._get(
                self.urls.api(KohaEndpoints.PATRONS),
                params={"cardnumber": cardnumber, "_match": "exact"},
            ),
            "patron lookup by cardnumber",
        )
        return response.json()

    async def get_patron(self, patron_id: int) -> dict:
        response = self._checked(
            await self._get(self.urls.api(KohaEndpoints.PATRON, patron_id=patron_id)),
            "patron fetch",
        )
        return response.json()

    async def get_patron_checkouts(self, patron_id: int) -> list[dict]:
        response = self._checked(
            await self._get(
                self.urls.api(KohaEndpoints.PATRON_CHECKOUTS, patron_id=patron_id),
                headers={"x-koha-embed": "item,item.biblio,library,renewals"},
            ),
            "patron checkouts fetch",
        )
        return response.json()

    async def get_patron_account(self, patron_id: int) -> list[dict]:
        response = self._checked(
            await self._get(
                self.urls.api(KohaEndpoints.PATRON_ACCOUNT, patron_id=patron_id)
            ),
            "patron account fetch",
        )
        return response.json()

    async def get_patron_holds(self, patron_id: int, *, old: bool = False) -> list[dict]:
        response = self._checked(
            await self._get(
                self.urls.api(KohaEndpoints.PATRON_HOLDS, patron_id=patron_id),
                params={"old": str(old).lower()},
                headers={"x-koha-embed": "biblio,pickup_library,item,+strings"},
            ),
            "patron holds fetch",
        )
        return response.json()

    async def get_pickup_locations(self, biblio_id: int):
        response = self._checked(
            await self._get(
                self.urls.api(KohaEndpoints.BIBLIO_PICKUP_LOCATIONS, biblio_id=biblio_id)
            ),
            "pickup locations fetch",
        )
        return response.json()

    async def place_hold(self, payload: dict) -> dict:
        response = self._checked(
            await self._post(self.urls.api(KohaEndpoints.HOLDS), json=payload),
            "place hold",
        )
        return response.json() if response.content else {}

    async def cancel_hold(self, hold_id: int) -> None:
        self._checked(
            await self._delete(self.urls.api(KohaEndpoints.HOLD, hold_id=hold_id)),
            "cancel hold",
        )

    async def renew_checkout(self, checkout_id: int) -> dict:
        response = self._checked(
            await self._post(
                self.urls.api(KohaEndpoints.CHECKOUT_RENEWAL, checkout_id=checkout_id)
            ),
            "renew checkout",
        )
        return response.json() if response.content else {}


koha_client = KohaClient()
