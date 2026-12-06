# Customer sign-up and sign-in with Google or Apple

These are customer web flows. The first successful sign-in creates a Sukilo
customer account; later sign-ins return the same account. A seller account
using the same email is separate and is not linked or signed in by these flows.

## 1. Configure each provider

- **Google:** Create a **Web application** OAuth client in Google Cloud. Add
  the frontend URL to **Authorized JavaScript origins** and configure any
  required OAuth consent screen test users. Set `GOOGLE_OAUTH_CLIENT_ID` in the
  backend environment to the web client ID.
- **Apple:** Enable **Sign in with Apple** for a primary App ID in the Apple
  Developer portal. Create a **Services ID** linked to that App ID and register
  the frontend domain and its exact HTTPS return URL. Set `APPLE_SERVICES_ID`
  in the backend environment to that Services ID, not the native bundle ID.
  Apple does not accept `localhost` or IP addresses as the web return URL.
  If you send emails to Apple relay addresses, register the sending domain or
  address with Apple’s private email relay service.

Apply migrations with `uv run alembic upgrade head` before enabling either
provider. An empty client ID disables that provider without affecting
password login. This flow verifies ID tokens returned by the browser SDK;
it does not exchange authorization codes or use provider refresh tokens.
No Google client secret or Apple signing key is needed for this flow.

## 2. Start a sign-in attempt

Call `POST /api/v1/auth/social/google/challenge` or
`POST /api/v1/auth/social/apple/challenge`. No body or authorization is needed.
The response contains:

```json
{
  "client_id": "your-public-provider-client-id",
  "challenge_token": "<one-time Sukilo challenge token>",
  "nonce": "<random value to pass to the provider>",
  "expires_in": 300
}
```

Keep `challenge_token` in the client. Pass `nonce` unchanged to the provider
SDK with `client_id`. Start a new challenge for each attempt, including
switching providers or retrying after expiration.

- **Google:** Initialize [Google Identity Services](https://developers.google.com/identity/gsi/web/reference/js-reference)
  with `client_id`, `nonce`, and a JavaScript `callback`. Read `credential`
  from the callback. That is the ID token.
- **Apple:** Initialize [Apple’s web SDK](https://developer.apple.com/documentation/signinwithapple/configuring-your-webpage-for-sign-in-with-apple)
  with `clientId`, the registered `redirectURI`, `scope: "name email"`,
  `nonce`, your own random `state`, and `usePopup: true`. Check that the
  returned state matches. Read `authorization.id_token` from the popup
  response. Apple may supply `user.name` only on the first authorization;
  pass `firstName` and `lastName` as the optional `first_name` and `last_name`.

## 3. Complete sign-in

Send `POST /api/v1/auth/social/google/login` or
`POST /api/v1/auth/social/apple/login` using the same provider as the
challenge. Use `credentials: "include"` for cross-origin browser requests
so the refresh cookie is saved. No Swagger Authorize token is needed.

```json
{
  "challenge_token": "<copy from step 2>",
  "id_token": "<copy the real ID token from the provider SDK>",
  "country_code": "NP",
  "locale_code": "en-NP"
}
```

Do not substitute a provider access token, authorization code, Apple `user.email`,
or a Swagger example for the ID token. `locale_code` defaults to `en`.
`first_name`, `last_name`, `device_id`, and `device_name` are optional.

Expect `200` with the usual customer session cookies and a body like:

```json
{
  "access_token": "<Sukilo access token>",
  "token_type": "bearer",
  "csrf_token": "<Sukilo CSRF token>",
  "is_new_account": true
}
```

`is_new_account` is `false` on later sign-ins. Use the **Sukilo**
`access_token` for protected endpoints and the normal customer refresh/logout
endpoints for session management. Sign-in itself does not grant seller roles.

## Troubleshooting

- **`401`:** The token or challenge could not be verified. Start a new
  challenge and make sure you pass the same nonce and provider through both calls.
- **`409`:** The verified address is already associated with a Sukilo
  account. Use its original sign-in method. Accounts are never linked by
  matching emails.
- **`422`:** A required input is invalid, or the provider cannot verify an
  email for a new account. Google accounts using third-party email addresses
  without Google Workspace verification should use email signup instead.
- **`503`:** The provider has not been configured or its signing keys are
  temporarily unavailable.

Social signup does not set a Sukilo password. Account actions that require
a Sukilo password can use the existing email reset flow to set one first.
The backend tests use locally signed tokens; live browser sign-in requires
your registered Google and Apple applications.
