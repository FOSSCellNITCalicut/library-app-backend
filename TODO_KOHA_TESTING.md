# Hosted Koha Integration TODO

## Completed

- [x] Configure the backend sample settings for the hosted Koha API and OPAC.
- [x] Smoke-test the backend `KohaClient` against `/items`, biblio metadata, and availability.
- [x] Verify public OPAC search and unauthenticated account/hold/renew routes.
- [x] Verify the backend `/health` route in-process.

## Remaining work (in order)

1. [x] Create and verify a disposable Koha patron (`B251194EC`) using Koha's authenticated REST API; successful OPAC login confirmed.
2. [ ] Start Docker, PostgreSQL, Redis, and the backend; verify `/health` over HTTP. **Blocked:** Docker daemon cannot be started without elevated permission, and local DB/Redis services are unavailable.
3. [ ] Verify backend browse, search, ISBN, and book-detail routes through the running API/database. **Blocked:** backend/database services are not running; direct Koha client calls pass.
4. [ ] Verify patron routes through the running app API (profile, fines, activity, holds, refresh, logout). Direct backend OPAC login/profile/fines flows were exercised, but API-level routes require the unavailable database.
5. [x] Verify place/cancel hold and renew using disposable records; the temporary hold was cancelled and checkout returned. Added compatibility for this Koha's legacy forms, which omit CSRF fields.
6. [x] Fix `PlaceHoldRequest` branch validation to accept hosted Koha branch codes such as `CPL`.
7. [x] Fix the backend test fake to match the `BookService` repository interface.
8. [x] Verified `/api/v1/opac/home` returns 200 with 14 new arrivals from the existing `library.nitc.ac.in` source. The hosted Koha has no populated public new-arrivals shelf, so the existing source is retained.
9. [ ] Run Flutter tests once the Flutter/Dart SDK is available.
10. [ ] Before production, use HTTPS and set production Koha URLs explicitly; do not use the test-server IP for production.

## Current test results

- Koha catalog client: passed (500 items, MARC-in-JSON metadata, and item availability).
- Test patron and backend OPAC login: passed. Profile/fines parsers return expected empty-test-account values; warnings note absent optional data markup.
- Backend OPAC hold, cancellation, and renewal service calls: passed against the test host; the temporary hold was cancelled and checkout returned.
- Backend unit tests: 80 passed, 1 upstream pytest deprecation warning.
- Backend `/health` and `/api/v1/opac/home`: 200 in-process.
- Full app/database API routes: not yet tested; local Docker/database are unavailable.
