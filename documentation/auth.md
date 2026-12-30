# Authentication

## Overview

The application authenticates users with verified NITC Google accounts. Koha is not an identity provider for the app: users never submit Koha passwords, the backend stores no Koha credentials or OPAC cookies, and clients never receive a Koha OAuth token.

The backend has two independent credentials:

- **App JWTs** authenticate requests from the client to this API. Access tokens are short-lived; refresh tokens are rotated and their hashes are stored in the database.
- **Koha OAuth2 client-credentials token** authenticates backend REST calls to Koha. The backend caches it until shortly before expiry and retries a request once after Koha returns 401.

## Google login

`POST /api/v1/auth/google/login` accepts a Google ID token and, for faculty, an employee ID:

```json
{
  "id_token": "<Google ID token>",
  "emp_id": "<faculty employee ID, if applicable>"
}
```

The backend verifies the token signature, audience, verified-email claim, and NITC hosted domain. Student roll numbers are extracted from the institutional email address. Faculty must provide an employee ID. That institutional identifier is used server-side to find exactly one Koha patron by `userid`; the resulting `patron_id` is persisted on the user row. If Koha is unavailable at login, patron linking is retried lazily by the next patron API call.

The response contains app access and refresh tokens plus the app user profile. It does not contain Koha credentials or identifiers that the client can use to make privileged Koha requests.

## Protected requests and logout

Protected routes validate the app access JWT and derive the user's institutional identifier from its `sub` claim. Patron-facing operations resolve `koha_patron_id` server-side from that authenticated user and do not accept a client-selected patron ID. Hold cancellation and checkout renewal additionally verify that the target record belongs to the resolved patron before mutating it.

`POST /api/v1/auth/refresh` accepts a refresh JWT. A successful refresh rotates the current token and retains one previous token hash to detect replay. Reuse of the immediately previous token revokes the session; unknown stale tokens are rejected without revoking the active session.

`POST /api/v1/auth/logout` invalidates refresh-token state and clears account-related Redis caches. Koha access does not use a patron OPAC session, so logout has no Koha cookie to revoke.

## Configuration

- `GOOGLE_OAUTH_CLIENT_ID` must identify the Google OAuth client that issued the ID token.
- `JWT_SECRET_KEY` signs app JWTs.
- `KOHA_BASE_URL`, `KOHA_OAUTH_CLIENT_ID`, and `KOHA_OAUTH_CLIENT_SECRET` configure backend Koha REST access. OAuth client credentials must be least-privilege and are never returned to clients.
- `LOGIN_RATE_LIMIT_ATTEMPTS` and `LOGIN_RATE_LIMIT_WINDOW_SECONDS` control per-IP rate limiting on the Google login endpoint.

Legacy Koha password login, remember-me encryption, `CGISESSID`, and stale OPAC-session reauthentication have been removed. Existing users must sign in with a verified Google account; account-to-patron linking is performed from the institutional ID.
