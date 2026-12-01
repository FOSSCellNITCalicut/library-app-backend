# Hosted Koha Integration TODO

## Completed

- [x] Configure the backend sample settings for the hosted Koha API and OPAC.
- [x] Smoke-test the backend `KohaClient` against `/items`, biblio metadata, and availability.
- [x] Verify public OPAC search and unauthenticated account/hold/renew routes.
- [x] Verify the backend `/health` route in-process.

## Remaining work (in order)

1. [x] Create and verify a disposable Koha patron (`B251194EC`) using Koha's authenticated REST API; successful OPAC login confirmed.
2. [x] Start Docker, PostgreSQL, Redis, and the backend; `/health` returns 200.
3. [x] Verify book browse/search/ISBN/details/availability, curriculum, catalog, and OPAC-home routes against a clean isolated database. The test database contains 412 books from the hosted Koha.
4. [x] Verify patron login, profile, fines, activity, book status, holds, refresh, and logout through the app API.
5. [x] Verify place/cancel hold and renew using disposable records; the temporary hold was cancelled and checkout returned. Added compatibility for this Koha's legacy forms, which omit CSRF fields.
6. [x] Fix `PlaceHoldRequest` branch validation to accept hosted Koha branch codes such as `CPL`.
7. [x] Fix the backend test fake to match the `BookService` repository interface.
8. [x] Verified `/api/v1/opac/home` returns 200 with 14 new arrivals from the existing `library.nitc.ac.in` source. The hosted Koha has no populated public new-arrivals shelf, so the existing source is retained.
9. [x] Run Flutter tests with `~/temp/flutter/bin/flutter test`.
10. [ ] Before production, use HTTPS and set production Koha URLs explicitly; do not use the test-server IP for production.
11. [ ] Decide how to handle the pre-existing `library_app` database volume: it still contains roughly 72k old catalog records. A separate fresh test database/API is running on port 8001 and contains the hosted Koha's 412 biblios; the old volume was not cleared.
12. [ ] Replace the local placeholder Google Books API key or disable enrichment for this test deployment; its worker currently logs Google API 400 errors.
13. [ ] Seed `catalog_books` for the fresh database if course-to-book recommendations are expected; `/api/v1/catalog/MA1001E` currently returns 200 with an empty list.

## Current test results

- Koha catalog client: passed (500 items, MARC-in-JSON metadata, and item availability).
- Test patron and backend OPAC login: passed. Profile/fines parsers return expected empty-test-account values; warnings note absent optional data markup.
- Backend OPAC hold, cancellation, and renewal service calls: passed against the test host; the temporary hold was cancelled and checkout returned.
- Backend unit tests: 80 passed, 1 upstream pytest deprecation warning.
- Flutter tests: passed (71 tests).
- Live backend API on port 8001 with isolated database: browse, search, ISBN, details, availability, curriculum, and OPAC-home passed. Patron login, profile, fines, activity, book-status, holds/form/place/cancel, renew, refresh, and logout passed; test holds/checkouts were cleaned up.
- `/api/v1/catalog/MA1001E` returned 200 but no rows in the fresh database because no course-to-book mappings are seeded there.
- The pre-existing API on port 8000 uses the older `library_app` database and can return stale biblios that do not exist on the new Koha; it was preserved.
- The Google Books enrichment worker logs HTTP 400 because `.env` contains a placeholder key; this is separate from Koha connectivity.
