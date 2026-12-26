"""Central registry of the Koha URLs used by the backend.

All endpoints are authenticated staff REST routes under
``<origin>/api/v1/...``. They are resolved from the origin of
``KOHA_BASE_URL`` because that setting may include the ``/api/v1/public``
prefix.
"""

from urllib.parse import urlsplit, urlunsplit

from app.core.config import settings


API_PREFIX = "/api/v1"


class KohaEndpoints:
    """Canonical path templates for every Koha endpoint the app uses."""

    # OAuth
    OAUTH_TOKEN = f"{API_PREFIX}/oauth/token"

    # Patrons
    PATRONS = f"{API_PREFIX}/patrons"
    PATRON = f"{API_PREFIX}/patrons/{{patron_id}}"
    PATRON_CHECKOUTS = f"{API_PREFIX}/patrons/{{patron_id}}/checkouts"
    PATRON_HOLDS = f"{API_PREFIX}/patrons/{{patron_id}}/holds"
    PATRON_ACCOUNT = f"{API_PREFIX}/patrons/{{patron_id}}/account"
    PATRON_ACCOUNT_DEBITS = f"{API_PREFIX}/patrons/{{patron_id}}/account/debits"
    PATRON_ACCOUNT_CREDITS = f"{API_PREFIX}/patrons/{{patron_id}}/account/credits"

    # Circulation
    CHECKOUTS = f"{API_PREFIX}/checkouts"
    CHECKINS = f"{API_PREFIX}/checkins"
    CHECKOUT_RENEWAL = f"{API_PREFIX}/checkouts/{{checkout_id}}/renewal"
    CHECKOUT_ALLOWS_RENEWAL = f"{API_PREFIX}/checkouts/{{checkout_id}}/allows_renewal"
    CHECKOUT_RENEWALS = f"{API_PREFIX}/checkouts/{{checkout_id}}/renewals"

    # Holds
    HOLDS = f"{API_PREFIX}/holds"
    HOLD = f"{API_PREFIX}/holds/{{hold_id}}"

    # Catalog
    ITEMS = f"{API_PREFIX}/items"
    BIBLIO = f"{API_PREFIX}/biblios/{{biblio_id}}"
    BIBLIO_ITEMS = f"{API_PREFIX}/biblios/{{biblio_id}}/items"
    BIBLIO_PICKUP_LOCATIONS = f"{API_PREFIX}/biblios/{{biblio_id}}/pickup_locations"


def absolute_api_url(base_url: str, path: str) -> str:
    """``<origin of base_url>`` + ``path``.

    Passing the resulting absolute URL to httpx bypasses the client's
    ``base_url``, so any ``/api/v1/public`` prefix on ``KOHA_BASE_URL`` is not
    inherited by staff endpoints.
    """
    parts = urlsplit(base_url)
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _fill(path_template: str, **params) -> str:
    if params:
        return path_template.format(**params)
    else:
        return path_template


class KohaURLs:
    """Resolve registered paths into request URLs for a Koha base URL."""

    def __init__(self, base_url: str | None = None):
        # remove '/' if present at end for safety reasons obv
        base = (base_url or settings.KOHA_BASE_URL).rstrip("/")
        self.origin = absolute_api_url(base, "")

    def api(self, endpoint: str, **params) -> str:
        """Absolute URL for an authenticated ``/api/v1`` endpoint."""
        return f"{self.origin}{_fill(endpoint, **params)}"
