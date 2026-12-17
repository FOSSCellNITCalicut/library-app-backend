import asyncio
import logging
import time
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.config import settings


logger = logging.getLogger(__name__)


class KohaError(Exception):
    """Base class for Koha client errors."""


class KohaServerError(KohaError):
    """Raised when Koha returns a 5xx response."""


def _absolute_api_url(base_url: str, path: str) -> str:
    """`<origin of KOHA_BASE_URL>` + `path`.

    KOHA_BASE_URL is the public namespace, e.g.
    `https://opac.example.org/api/v1/public`, while Koha's OAuth2 token
    endpoint and staff-only endpoints (checkouts/checkins) live outside
    it, under `/api/v1/...` with no `/public` segment. Passing the
    absolute URL to httpx bypasses the client's `base_url`, so the
    `/public` prefix is not inherited.
    """
    parts = urlsplit(base_url)
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class KohaClient:
    def __init__(self):
        self.base_url = settings.KOHA_BASE_URL
        self.token_url = settings.KOHA_OAUTH_TOKEN_URL or _absolute_api_url(settings.KOHA_BASE_URL, "/api/v1/oauth/token")

        # Staff-only circulation endpoints live outside the public
        # namespace: /api/v1/checkouts, not /api/v1/public/checkouts.
        self.checkout_url = _absolute_api_url(settings.KOHA_BASE_URL, "/api/v1/checkouts")
        self.checkin_url = _absolute_api_url(settings.KOHA_BASE_URL, "/api/v1/checkins")

        self.client = httpx.AsyncClient(
            base_url=settings.KOHA_BASE_URL,
            timeout=30,
        )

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

            try:
                response = await self.client.post(
                    self.token_url,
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
                    self.token_url,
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

    async def _get(self, path: str, **kwargs) -> httpx.Response:
        """GET with a Bearer token attached, retrying once on 401.

        A 401 means Koha rejected our token (expired, revoked or the API key
        was regenerated), so drop the cached token and ask for a fresh one.
        """
        # Again ideally it should fail in production immediately at startup.
        if not self.oauth_configured:
            raise RuntimeError("Koha OAuth credentials are not configured")

        headers = dict(kwargs.pop("headers", None) or {})

        token = await self._get_access_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        response = await self.client.get(path, headers=headers, **kwargs)

        if response.status_code == 401 and token:
            logger.info("Koha rejected the OAuth2 token (401); refreshing %s", path)

            # Only invalidate if this is still the cached token. 
            self._invalidate_token(failed_token=token) # Another coroutine may have already refreshed it.
        
            new_token = await self._get_access_token()
            if new_token:
                headers["Authorization"] = f"Bearer {new_token}"
                response = await self.client.get(path, headers=headers, **kwargs)

        return response

    async def _post(self, path: str, json, **kwargs) -> httpx.Response:
        """POST with OAuth authentication, retrying once on 401."""
        # Again ideally it should fail in production immediately at startup.
        if not self.oauth_configured:
            raise RuntimeError("Koha OAuth credentials are not configured")

        headers = dict(kwargs.pop("headers", None) or {})

        # Same mechanism as the previous `_get` function
        token = await self._get_access_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        response = await self.client.post(
            path,
            json=json,
            headers=headers,
            **kwargs,
        )

        if response.status_code == 401:
            logger.info("Koha rejected OAuth2 token (401); refreshing %s", path)

            self._invalidate_token(token)

            new_token = await self._get_access_token()

            if new_token:
                headers["Authorization"] = f"Bearer {new_token}"

                response = await self.client.post(
                    path,
                    json=json,
                    headers=headers,
                    **kwargs,
                )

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
                "/items",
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
                f"/biblios/{biblio_id}/items",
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
                f"/biblios/{biblio_id}",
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
                self.checkout_url,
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
                self.checkin_url,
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

koha_client = KohaClient()
