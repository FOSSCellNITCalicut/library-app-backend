"""Central Koha URL registry resolves staff and public endpoints correctly."""

from app.integrations.koha.urls import KohaEndpoints, KohaURLs


def test_staff_endpoints_resolve_from_origin():
    urls = KohaURLs("https://opac.example.org/api/v1/public")

    assert urls.api(KohaEndpoints.OAUTH_TOKEN) == "https://opac.example.org/api/v1/oauth/token"
    assert (
        urls.api(KohaEndpoints.PATRON_CHECKOUTS, patron_id=58)
        == "https://opac.example.org/api/v1/patrons/58/checkouts"
    )
    assert (
        urls.api(KohaEndpoints.CHECKOUT_RENEWAL, checkout_id=23)
        == "https://opac.example.org/api/v1/checkouts/23/renewal"
    )
    assert (
        urls.api(KohaEndpoints.HOLD, hold_id=1)
        == "https://opac.example.org/api/v1/holds/1"
    )


def test_catalog_endpoints_resolve_from_origin():
    urls = KohaURLs("https://opac.example.org/api/v1/public")

    assert urls.api(KohaEndpoints.ITEMS) == "https://opac.example.org/api/v1/items"
    assert (
        urls.api(KohaEndpoints.BIBLIO, biblio_id=897)
        == "https://opac.example.org/api/v1/biblios/897"
    )
    assert (
        urls.api(KohaEndpoints.BIBLIO_ITEMS, biblio_id=897)
        == "https://opac.example.org/api/v1/biblios/897/items"
    )
