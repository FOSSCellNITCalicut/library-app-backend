# Self Checkout – System Logic

## Overall workflow

1. Kiosk detects books through RFID.
2. Kiosk generates and signs a QR containing the currently detected item IDs.
3. User opens Self Checkout in the mobile app.
4. App checks authentication and prompts for Google Sign-In if required.
5. User scans the kiosk QR.
6. App sends the QR payload and application access token to the backend.
7. Backend authenticates the user and validates the QR.
8. Backend checks the books with Koha and creates a checkout session.
9. App displays all detected books and allows the user to add or remove books.
10. App sends the final selection to the backend.
11. User confirms the checkout.
12. Backend executes the checkout through Koha.
13. App displays the final checkout result.
14. User returns all unselected or unsuccessfully checked-out books to the shelves.

**Responsibility separation:**

- Kiosk: Detect books and generate signed QR codes.
- Mobile app: Authenticate the user, scan QR codes, manage book selection, and obtain confirmation.
- Backend: Verify identity, validate QR codes, manage checkout sessions, validate selections, and execute Koha transactions.
- Koha: Maintain the authoritative circulation records.
- RFID security gate: Detect unchecked-out books being carried through the library exit.

# Detailed Logic of each component

## 1. Kiosk-side logic

The kiosk is responsible for detecting books, generating QR codes, and signing the QR payload.

### Book detection

1. The RFID reader continuously detects books placed in its reading area.
2. The existing `rfid.py` service maintains the list of currently detected books in `active_books.json`.
3. The kiosk reads this file to obtain the current list of books.
4. Only books currently detected by the RFID reader should be included in the QR payload.
5. When a book is removed, it must be excluded from subsequent QR payloads.

### QR generation

1. Generate a new QR payload every 5 seconds, and whenever the detected book list changes.
2. If no books are detected, do not generate a valid checkout QR code.
3. Each QR payload must contain:
   - `version`: Payload format version.
   - `reader_id`: Unique identifier of the kiosk.
   - `items`: List of currently detected Koha item IDs.
   - `issued_at`: Unix timestamp indicating when the QR was generated.
   - `nonce`: A newly generated cryptographically secure random value for every QR.
   - `signature`: Ed25519 digital signature.

Example payload:

```json
{
  "version": 1,
  "reader_id": "kiosk-01",
  "items": ["63000", "09034"],
  "issued_at": 1796209147,
  "nonce": "random_unique_value",
  "signature": "digital_signature"
}
```

### Signing and displaying

1. Sign the payload using the kiosk's Ed25519 private key.
2. The private key must remain securely stored on the kiosk and must never be exposed to the mobile app.
3. Display the signed payload as a QR code.
4. Refresh the QR code every 5 seconds with a new timestamp, nonce, and signature.
5. Display the currently detected books, their count, and the QR countdown.
6. If the RFID reader is disconnected or the book data cannot be read, display an appropriate error instead of presenting stale book data as current.

---

## 2. Mobile app logic (Flutter)

The mobile app is responsible for authenticating the user, scanning the QR code, managing the proposed checkout list, and obtaining confirmation.

### Authentication

1. When the user opens Self Checkout, check whether a valid application session exists.
2. If the user has not logged in, prompt them to sign in using Google.
3. Send the Google ID token to the backend for verification.
4. The backend verifies the Google account and checks whether it belongs to an eligible NITC user.
5. Once verified, the backend issues application access and refresh tokens.
6. Store these tokens securely on the device using Flutter Secure Storage.
7. For subsequent visits, reuse the application session instead of requiring Google Sign-In every time.

### QR scanning

1. Once authentication is complete, open the QR scanner.
2. Scan the QR displayed on the kiosk.
3. Extract the complete signed QR payload.
4. Immediately send the payload to the backend along with the application's access token.

**API:**

`POST /api/v1/app/self-checkout/sessions`

Request:

```json
{
  "qr_payload": {
    "version": 1,
    "reader_id": "kiosk-01",
    "items": ["63000", "09034"],
    "issued_at": 1796209147,
    "nonce": "random_unique_value",
    "signature": "digital_signature"
  }
}
```

Authentication header:

```http
Authorization: Bearer <app_access_token>
```

### Checkout session and book selection

1. Receive the validated book details and checkout session ID from the backend.
2. Display all detected books to the user.
3. Allow the user to remove books they do not wish to borrow.
4. Never allow users to add books to the session.
5. Maintain the original detected item list separately from the user's selected item list.
6. Display the final selected books and their details before confirmation.

### Checkout confirmation

1. When the user confirms, send the selected item IDs and session ID to the backend.
2. The backend validates the selection against the original detected items and any subsequently validated additions.
3. Lock the selection while the checkout operation is being processed.
4. Display the checkout result returned by the backend, including successful and failed items.

**API:**

`POST /api/v1/app/self-checkout/sessions/{session_id}/confirm`

Example request:

```json
{
  "selected_items": ["63000"]
}
```

The app should also provide a clear reminder to return all unselected or unsuccessfully checked-out books to their respective shelves.

---

## 3. Backend logic (FastAPI)

The backend is responsible for user authentication, QR verification, checkout session management, book validation, and communication with Koha.

### User authentication

1. Receive the Google ID token from the mobile app.
2. Verify the token using Google's verification mechanism.
3. Validate the user's NITC email and identity.
4. Map the verified user to their corresponding Koha patron account.
5. Issue application access and refresh tokens.
6. For subsequent requests, authenticate using the application's access token rather than requiring a new Google login.

### QR validation and checkout session creation

When the backend receives a request to create a checkout session:

1. Authenticate the user using the application access token.

2. Retrieve the public key registered for the QR's `reader_id`.

3. Verify the Ed25519 signature using that kiosk's public key.

4. Reconstruct the signed payload using the exact canonical JSON serialization used by the kiosk.

5. Verify that the QR timestamp is within the allowed validity window (approximately 5 seconds).

6. Check that the nonce has not already been used.

7. Atomically consume the nonce using Redis (`SET NX EX`) to prevent replay attacks.

8. Validate the item IDs and retrieve their details from Koha.

9. Check the user's borrowing eligibility and relevant circulation restrictions.

10. Create a server-side checkout session containing:

    - Unique session ID.
    - Authenticated patron ID.
    - `detected_items`: Original item IDs received in the signed QR.
    - `selected_items`: Initially the same as `detected_items`.
    - Kiosk ID.
    - Session creation time.
    - Session expiry time.
    - Session status.

11. Return the session ID and validated book details to the mobile app.

The checkout session should remain valid for approximately 1–2 minutes, independently of the QR's 5-second validity.

### Updating the selected books

Provide an endpoint to update the user's selection before confirmation.

**API:**

`PATCH /api/v1/app/self-checkout/sessions/{session_id}`

Example request:

```json
{
  "selected_items": ["63000"]
}
```

Backend responsibilities:

1. Authenticate the user and verify session ownership.
2. Ensure the session is still active and has not expired.
3. Ensure the session has not entered checkout processing.
4. Verify that every selected item belongs to the original detected list or has been separately validated as an allowed addition.
5. Update `selected_items` in the server-side session.
6. Return the updated selection.

Removing an item from the selection does not modify the original signed QR payload or the original detected item list.

### Confirming checkout

When the backend receives the confirmation request:

1. Authenticate the user using the application access token.
2. Retrieve the checkout session using the supplied session ID.
3. Verify that:
   - The session exists.
   - The session belongs to the authenticated user.
   - The session has not expired.
   - The session has not already been completed or cancelled.
4. Atomically transition the session from `ACTIVE` to `PROCESSING` to prevent concurrent confirmation requests.
5. Retrieve the selected item IDs from the server-side session. Do not blindly trust a new list supplied by the mobile app.
6. Execute the checkout operation through the Koha API using the authenticated patron and selected item IDs.
7. Record the outcome of each item.
8. Mark the session as completed and return the checkout results to the mobile app.

The backend must handle partial failures. For example, if three books are selected and Koha accepts only two, the response should identify the successful and failed items separately.

---

## 4. Important security and implementation considerations

- **QR authenticity:** Ed25519 signatures ensure that the QR payload was generated by a trusted kiosk and has not been modified.
- **QR expiry:** The backend must reject expired QR payloads.
- **Replay protection:** Every QR must have a unique nonce, and the backend must consume each nonce only once.
- **User authentication:** The backend must identify the patron from the authenticated application session, never from client-supplied patron IDs.
- **Session security:** Checkout sessions must be tied to the authenticated patron and must not be reusable.
- **Private key security:** The kiosk's private key must never be exposed to the mobile app or included in frontend code.
- **Koha as the source of truth:** The actual circulation operation must be performed through Koha. The app's database must not independently mark books as checked out.
- **Duplicate requests:** The confirmation endpoint must be protected against duplicate checkout attempts.
- **Physical security:** The existing RFID security gate is responsible for detecting unchecked-out books leaving the library.


