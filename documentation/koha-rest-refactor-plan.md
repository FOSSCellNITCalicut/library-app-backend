# Koha REST Refactor Plan (Koha 26.11)

## Implementation status

The code wiring described below is implemented on the `refactor/koha-rest-wiring` branch:

- Google-only login; no Koha password, remember-me, OPAC cookie, or stale-session retry code.
- The Koha REST client is wired through the patron domain into user profile, account activity, fines, holds, renewals, and self-checkout loan-capacity flows.
- `koha_patron_id` is resolved from the authenticated user's institutional `userid` and cached in the user row; patron-owned mutations verify ownership server-side.
- OAuth client credentials are required by configuration; REST errors are mapped to stable API errors, including one OAuth refresh retry on 401.
- Database migration `f3a1c2b4d5e6` removes `cgisessid` and `creds_enc`, renames the Google verification timestamp, and adds `koha_patron_id`.
- Legacy OPAC parser/login tests were replaced by patron REST, Google auth, and self-checkout tests. Backend app tests pass.

The live-instance checks listed at the end still require validation against the NITC Koha deployment and the production OAuth client's permissions.

## Goal
Remove patron-to-Koha OPAC login/HTML scraping. Users authenticate to this app via Google only; the backend uses a single staff OAuth2 client-credentials token (`KOHA_OAUTH_CLIENT_ID`/`KOHA_OAUTH_CLIENT_SECRET`) for Koha REST calls.

## Current HTML-scraping surfaces (to remove/replace)

| Current implementation | Used by | What it does |
|---|---|---|
| `app/domains/auth/koha_opac.py` + `app/domains/auth/account_parser.py` (BeautifulSoup/lxml) | `app/domains/auth/service.py`, `app/domains/users/service.py` | OPAC login (`opac-user.pl`) to obtain `CGISESSID`; parses account/charges/holds/hold-form; submits hold/cancel/renew via OPAC forms with CSRF/session handling. |
| `app/domains/auth/service.py` (`_koha_login`, `reauthenticate`, `call_with_koha_retry`, `KohaSessionExpired`, stored `creds_enc`) | auth + users + self-checkout | Patron credential validation against Koha, remember-me Koha password, stale OPAC-session retry. |
| `app/domains/self_checkout/service.py` | self-checkout | Fetches patron loan summary via OPAC account scrape (`get_patron_account`). |
| `app/domains/opac_home/service.py` | `/api/v1/opac/home` | Scrapes `https://library.nitc.ac.in/` homepage for new-arrival `biblionumber` links/covers (not Koha OPAC auth). |

Already REST (keep/extend): `app/integrations/koha/client.py` (`/items`, `/biblios/{id}/items`, `/biblios/{id}` MARC, `/checkouts`, `/checkins`).

## Replacement map (HTML/action -> Koha 26.11 REST)

| Existing behavior | Replace with | Notes / permission checks |
|---|---|---|
| Patron login / password validation (`_koha_login`, OPAC form POST) | Remove. | Use Google as app identity; use existing OAuth2 client-credentials token for Koha. This is a product/auth-model change, not an endpoint swap. |
| Logout OPAC session (`_koha_logout`) | Remove. | Keep app refresh-token revocation only (`logout()` in `auth/service.py`). |
| Reauth/stale-session retry (`reauthenticate`, `call_with_koha_retry`, `cgisessid`) | `KohaClient` OAuth token refresh (already implemented) + normal app auth. You can remove the refresh flow of CGISESSID| Delete OPAC session state from request path.|
| Resolve app user -> Koha patron | `GET /api/v1/patrons?q={"userid":"<roll_no_or_emp_id>"}&_per_page=1` (confirm `userid` vs `cardnumber` on NITC instance. This mapping should be accurate) | Must return exactly 1 match; fail on 0/multiple. Store `koha_patron_id` on `users`. Resolve server-side from JWT identity only (no client-supplied patron_id). |
| Account/profile + checkouts/loan summary (`get_patron_account`, `parse_account_page`) | `GET /api/v1/patrons/{patron_id}` and `GET /api/v1/patrons/{patron_id}/checkouts` (`x-koha-embed: item,item.biblio,library,renewals` as needed) | Powers `/user/me`, book-status, self-checkout capacity. Map `checkout_id -> issue_id`, `due_date`, `renewals_count`, biblio title/author. Loan limit is not in checkouts; confirm source (patron/category policy) or retain current roll-prefix rule temporarily. Requires circulate/borrowers read perms as applicable. |
| Fines/charges (`get_patron_charges`, `parse_charges_page`, `opac-account.pl`) | `GET /api/v1/patrons/{patron_id}/account` | Powers `/user/fines`, `/user/fines/history`, `/user/account/activity`. Map account balance/outstanding debit-credit lines to existing schemas. Requires `borrowers:edit_borrowers` + `updatecharges:remaining_permissions` (confirm client has `updatecharges`). |
| Holds list (`parse_holds`) | `GET /api/v1/patrons/{patron_id}/holds?old=false` (`x-koha-embed: biblio,pickup_library,item,+strings`) | Map `hold_id -> reserve_id`, `biblio_id`, title, branch, status. |
| Hold form / pickup branches (`get_hold_form`, `parse_hold_form`) | `GET /api/v1/biblios/{biblio_id}/pickup_locations` (confirm exact 26.11 path/shape) | Replaces CSRF token + branch scrape. Holdability derived from pickup-location response / hold eligibility errors. |
| Place hold (`place_hold`, OPAC reserve POST) | `POST /api/v1/holds` (`patron_id`, `biblio_id`, `pickup_library_id`, etc.) | Replaces form CSRF flow. Confirm required hold permission (`reserveforothers`/circulation hold perms per instance policy). Map 403/409 to user-facing messages. |
| Cancel hold (`cancel_hold`, `opac-modrequest.pl`) | `DELETE /api/v1/holds/{hold_id}` (confirm preferred 26.11 cancel route) | Validate hold belongs to resolved patron before mutation. |
| Renew (`renew_book`, `opac-renew.pl`) | `POST /api/v1/checkouts/{checkout_id}/renewal` | Direct replacement (`issue_id` == `checkout_id`). Map Koha 403 `error_code` (`too_many`, `on_reserve`, `too_soon`, etc.) to existing messages. |

## Planned code changes

1. **`app/integrations/koha/client.py`**: add REST methods (`get_patron_by_userid/cardnumber`, `get_patron`, `get_patron_checkouts`, `get_patron_account`, `get_patron_holds`, `get_pickup_locations`, `place_hold`, `cancel_hold`, `renew_checkout`); return structured errors for writes; make OAuth config required/fail-fast.
2. **`app/domains/auth/`**: remove `koha_opac.py` and `account_parser.py`; simplify `service.py` to Google-only login + Koha patron resolution; remove Koha password/remember-me/reauth/retry/session-expired flow; keep JWT, Google verification, rate limiting, app logout.
3. **`app/api/v1/auth.py` + auth schemas**: remove Koha password/remember-me fields and legacy Koha-login path as product decides; keep `/auth/google/login`, `/auth/refresh`, `/auth/logout`.
4. **`app/domains/users/service.py`**: replace OPAC calls with `KohaClient` REST calls; keep response schemas stable; keep Redis account/charges cache but source from REST.
5. **`app/domains/self_checkout/service.py`**: fetch loan count/limit via REST; remove `cgisessid`/OPAC dependency.
6. **`app/domains/users/models.py` + migration**: drop `cgisessid`, `creds_enc`, and `is_google_verified`; retain `google_sub`, `user_type`, `emp_id`, and `last_login_at`, and add/populate `koha_patron_id` lazily from Koha.
7. **Tests**: replace OPAC HTML/parser tests (`app/tests/domains/auth/test_koha_login.py`, `app/tests/integrations/test_koha_client.py` adjustments as needed) with REST-client mocked tests.

## Security/correctness requirements
- Enforce server-side patron scoping on every endpoint (BOLA/IDOR risk moves into app when using a staff token).
- Never accept patron identifiers from clients for Koha operations; derive from authenticated app user.
- Use a dedicated least-privilege Koha API client; keep secrets in env; rotate on leak.
- Do not log tokens/secrets/full patron PII.
- Handle Koha 401 (refresh), 403 (permission/policy), 404, 409 deterministically.
- Confirm Koha audit trail behavior (actions attributed to API client) is acceptable.
- Keep rate limiting on auth endpoints.

## Not replaced / production validation still required
- `app/domains/opac_home/service.py` scrapes `library.nitc.ac.in` (external site), not Koha patron auth; keep unless product accepts a different Koha-sourced "new arrivals" feed.
- Confirm on the NITC Koha 26.11 instance: patron lookup field (`userid` vs `cardnumber`), pickup-locations endpoint path/shape, cancel-hold route, hold permission name, `updatecharges` availability, loan-limit source, and renewal error-code payloads.
- Migration: existing users re-link/login via Google; stored Koha credentials/sessions are retired.
