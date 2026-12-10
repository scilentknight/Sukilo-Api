# Customer and seller registration API

Customer and seller accounts are independent. The same email or phone can be
used in both portals, but each account has its own ID, credentials, verification,
and sessions. A customer must still register in the Seller Portal. Seller email
verification activates the seller login; applying to sell in each marketplace
country is a separate step.
Use `/api/v1/auth/...` for customer authentication and `/api/v1/vendor/...`
for vendor authentication. Use the same portal all the way through an OTP
or reset flow; a code or reset grant issued for one portal will not work in
the other.

For customer signup and login with Google or Apple, see the
[customer social sign-in guide](customer-social-login.md).

Run `uv run alembic upgrade head` before starting the API. See
[Existing sellers](#existing-sellers-and-staff) for the account-split rollout.
If local `REDIS_URL` points to `localhost:6379`, start Redis
or leave `REDIS_URL` empty for the single-process development limiter. A
configured Redis instance that cannot be reached makes authentication return
`503`; it does not bypass limits. Production requires Redis.

Use synthetic accounts and files for the examples. If SMTP is configured,
read OTPs from the actual mailbox. With no SMTP in local development, the
response includes `dev_code` and the message is written to the development
outbox. Production responses never include the code.

## 1. Load the country and dialing-code choices

Call `GET /api/v1/market/countries`. No authorization is needed. It returns
`200` and a JSON array with Nepal (`NP`, `+977`), United Arab Emirates (`AE`,
`+971`), Vietnam (`VN`, `+84`), and Cambodia (`KH`, `+855`) on a newly migrated
database. Here is the Nepal entry:

```json
{
  "country_id": "4e500000-0000-0000-0000-000000000000",
  "code": "NP",
  "name": "Nepal",
  "default_locale_code": "ne",
  "default_currency_code": "NPR",
  "timezone": "Asia/Kathmandu",
  "phone_country_code": "+977",
  "status": "ACTIVE",
  "checkout_enabled": false,
  "languages": [
    {"language_code": "en", "locale_code": "en-NP", "language_name": "English", "native_name": "English", "direction": "LTR"},
    {"language_code": "ne", "locale_code": "ne-NP", "language_name": "Nepali", "native_name": "नेपाली", "direction": "LTR"}
  ]
}
```

Send `code` as `country_code` when registering. `country_id` is the UUID
returned by the backend and is not an input for this flow. Use `phone_country_code` to
build a complete phone number, not as the country value. Use `languages` for
the language picker and send the selected `locale_code`. Nepal uses `NP` for
the country and `ne` for Nepali. Existing locale values such as `en` remain valid.
`checkout_enabled` does not affect signup or seller applications.

## 2. Register a customer or a seller

- Customer: `POST /api/v1/auth/register`.
- New seller: `POST /api/v1/vendor/register`, from the
  `/vendor/vendor-registration` screen. The JSON fields are identical, but
  this creates a separate account. Use this endpoint even if the person
  already has a customer account. Existing migrated sellers use password recovery
  instead of registering again.

```json
{
  "first_name": "Aayush",
  "last_name": "Sharma",
  "email": "buyer@example.com",
  "phone_e164": null,
  "password": "<choose a password>",
  "password_confirmation": "<repeat the same password>",
  "country_code": "NP",
  "locale_code": "en-NP"
}
```

`first_name` and `last_name` are required and trimmed. Each can be up to 100
characters; use the person's actual name, not the shop's name. `email` is used
for verification, sign-in, and recovery. Change it to an address you control
when testing with SMTP. `phone_e164` is optional: omit it, send `null`, or send
the full number with its leading `+` and dialing code. Email verification does
not verify that phone number. An unverified phone cannot be used to sign in.

Replace the angle-bracket placeholders before submitting. `password` is
8–128 characters with an uppercase letter, lowercase letter,
decimal digit, and special character. `password_confirmation` is optional in
the API; if supplied, it must exactly match `password`.

Expect `202 Accepted`:

```json
{
  "challenge_id": "48d408c4-5e29-4584-a4bd-4eb1a6b75b63",
  "message": "If eligible, a verification message was sent.",
  "dev_code": "042681"
}
```

**Copy the returned `challenge_id`.** Use the six-digit code from the email
or the local `dev_code`. Keep it as a string so leading zeroes survive. The
`202` response alone does not confirm that an account was created or that
mail was sent: for example, an existing active account receives a generic
response without a new code.

## 3. Verify registration and sign in

From the customer verification screen, call `POST /api/v1/auth/otp/verify`.
From the vendor verification screen (`/vendor/vendor-registration/verify-otp`),
call `POST /api/v1/vendor/otp/verify`. The body is the same:

```json
{
  "challenge_id": "48d408c4-5e29-4584-a4bd-4eb1a6b75b63",
  "purpose": "REGISTER",
  "code": "042681"
}
```

Success is `200` with `{"verified": true, "grant": null}`. Registration
activation does not issue a sign-in token. The code normally expires in five
minutes. If it is lost or expires, call `POST /api/v1/auth/otp/resend` for
customers or `POST /api/v1/vendor/otp/resend` for vendors using
`{"challenge_id": "<latest challenge ID>", "purpose": "REGISTER"}`. This
returns a new `202` response. Use the **new** ID and code; the old pair is no
longer valid. The default resend wait is 30 seconds. After five wrong
registration codes, the next attempt or resend returns `429` with
`Retry-After`; wait that long, then resend for a fresh code.

Now call `POST /api/v1/auth/login` for the customer portal or
`POST /api/v1/vendor/login` for the vendor portal (`/vendor/login` on the app).
Use the credentials chosen in the matching portal. For example, if
`buyer@example.com` is registered in both portals, the seller login checks
only the seller password. The two logins use different refresh cookies, so
one does not replace the other in the browser.

```json
{
  "identifier": "buyer@example.com",
  "password": "<password chosen during signup>",
  "country_code": "NP"
}
```

`identifier` is the account email or a verified phone. `country_code` is the
active marketplace being accessed. Omit `device_id` and `device_name` in
Swagger. The application can send them automatically if it has a client ID
or a label, such as `Chrome on Windows`; neither is needed for login.
Success is `200`:

```json
{
  "access_token": "<JWT from this login>",
  "token_type": "bearer",
  "csrf_token": "<CSRF value for cookie-based refresh and logout>"
}
```

In Swagger, click **Authorize** and paste only the `access_token`; Swagger
adds the `Bearer` prefix. For seller actions, authorize with the token from
`/api/v1/vendor/login`. In another API client, send
`Authorization: Bearer <access_token>`. Public signup, verification, login,
and password-recovery calls don't need authorization. Call `GET /api/v1/me`
to confirm `first_name`, `last_name`, and
`full_name`, for example `Aayush Sharma`. Existing accounts without names
return `null` rather than a guessed name. The refresh token is returned as an
HttpOnly cookie, not in this JSON. For browser refresh and logout, use
`/api/v1/auth/token/refresh` and `/api/v1/auth/logout` on the customer side;
use `/api/v1/vendor/token/refresh` and `/api/v1/vendor/logout` on the seller side.

## 4. Recover the password if needed

This flow is optional if sign-in worked. From the customer portal, call
`POST /api/v1/auth/password/forgot`. From `/vendor/forgot-password`, call
`POST /api/v1/vendor/password/forgot`:

```json
{
  "email": "buyer@example.com",
  "country_code": "NP",
  "locale_code": "en-NP"
}
```

The response is `202` with the same shape as Step 2 and a **different**
challenge. If the email is not registered in the selected portal, the response
is still `202`, but there is no code to verify. To request another recovery
code, repeat this call, subject to rate limits.

For customers, call `POST /api/v1/auth/otp/verify`. From
`/vendor/forgot-password/verify-otp`, call `POST /api/v1/vendor/otp/verify`.
Use `"purpose": "RESET"`:

```json
{
  "challenge_id": "e85efe57-d31e-46f7-ae9a-bd1524640466",
  "purpose": "RESET",
  "code": "025746"
}
```

Success is `200` with `{"verified": true, "grant": "<one-time reset grant>"}`.
**Copy the `grant` returned by this verification call.** The OTP code, challenge
ID, and login token cannot be used as the grant. Use a signup challenge only
with `REGISTER` and a recovery challenge only with `RESET`.

For customers, use `POST /api/v1/auth/password/reset`. From
`/vendor/forgot-password/new-password`, use `POST /api/v1/vendor/password/reset`:

```json
{
  "grant": "<paste the grant returned by RESET verification>",
  "new_password": "<choose a new password>",
  "locale_code": "en-NP"
}
```

Expect `200` with `{"message": "Password was reset."}`. The grant is single-use,
the new password follows the signup password rules, and existing sessions are
revoked only for the account whose password changed.
Sign in again to continue with the new password.

### Vendor staff invitations and approval

In Swagger, use **Vendor Owner & Staff — My Application** for the invitee and
**Vendor Owner — Review Staff Applications** for the vendor owner. Both use the existing
`POST /api/v1/vendor/login` endpoint.

The vendor owner sends `POST /api/v1/vendor/team/invitations` with
`vendor_id`, `country_code`, `email`, and `role_code`. The emailed link is
single-use and expires after seven days. Set `VENDOR_STAFF_SETUP_URL` to the
Seller Portal's acceptance page if it differs from `/vendor/staff/accept`.

1. The invitee signs in with the seller account for the invited email and
   calls `POST /api/v1/vendor/team/onboarding/{invitation_id}/accept`.
   Use `GET /api/v1/vendor/team/onboarding/{invitation_id}` for status and
   any review feedback.
2. The invitee can optionally upload proof of employment or authorization
   as a PDF, PNG, or JPEG up to 10 MB at
   `PUT /api/v1/vendor/team/onboarding/{invitation_id}/evidence`. Use
   multipart form data with a `file` field. The system does not ask for a
   government ID. Private uploads require `VENDOR_DOCUMENT_ENCRYPTION_KEY`.
3. The invitee calls `POST /api/v1/vendor/team/onboarding/{invitation_id}/submit`.
   Proof is not required to submit or approve.
4. The owner lists applications with `GET /api/v1/vendor/team/applications`
   using `vendor_id` and `country_code`. The owner reviews any submitted proof
   and calls `POST /api/v1/vendor/team/applications/{invitation_id}/decision`
   with `APPROVED`, `CORRECTIONS_REQUIRED`, or `REJECTED` and the current
   `submission_revision`. Corrections and
   rejection require a reason and allow the invitee to resubmit.
5. The owner can change an approved role with
   `PATCH /api/v1/vendor/team/applications/{invitation_id}/role` using
   `role_code` and `reason`. Staff sign in again after approval or role changes.
   To cancel an invitation or remove staff access in that market, use
   `POST /api/v1/vendor/team/applications/{invitation_id}/revoke` with a reason.

`VENDOR_CATALOG_STAFF` can write catalog drafts and make taxonomy requests,
but cannot publish offers. `VENDOR_FULFILLMENT_STAFF` can manage warehouses.
`VENDOR_FINANCE_STAFF`, `VENDOR_MARKETING_STAFF`, `VENDOR_SUPPORT_STAFF`, and
generic `VENDOR_STAFF` do not yet have mapped operational permissions. The
staff invite and role update endpoints cannot assign the `VENDOR_OWNER` role.

The previous `/api/v1/vendor/staff/...` URLs still work for existing clients.
Swagger shows the canonical `/api/v1/vendor/team/...` routes.

### Existing sellers and staff

The migration preserves seller applications, vendor IDs, and staff memberships.
It moves seller access to a separate account without copying the customer
password. Affected users keep their customer password but must sign in again.
On the Seller Portal, use **Forgot password** with the existing verified seller
email and complete the steps above to set a seller password. Do not register a
replacement seller account or recreate applications.

Stop the old API before applying migration `20261207_0047`, and start the
updated API afterward. The old API cannot safely look up the same email in
two accounts. Before rollout, resolve any active legacy seller account missing
a verified recovery email; the migration stops if it finds one. If accounts
share an email or phone across portals, downgrading requires reconciling those
accounts first.

### Reading request fields and errors in Swagger

Expand an endpoint to see its **Request body fields** table directly in the
operation. The table shows which fields are required, accepted values and
formats, defaults, and what to enter. The **Parameters** section does the same
for path, query, and header inputs. **Example Value** shows sample data;
**Server response** contains the real values from your request.

For `422`, read `detail[].loc` for the field and `detail[].msg` for the fix.
For example `["body", "code"]` means the JSON body must contain the six-digit
OTP in quotes, such as `"042681"`; `["body", "identifier"]` points to the
login email or verified international phone. A well-formed login that fails
returns a generic `401`; it does not reveal which credential was wrong.
On an expired or mismatched challenge (`400`), recheck the portal and
purpose or request a new code. On `429`, wait the seconds in `Retry-After`.

## 5. Fetch the seller checklist and create a draft

Creating a draft requires a verified seller account. A customer token returns
`403` with code `VENDOR_ACCOUNT_REQUIRED`.

Call the public endpoint
`GET /api/v1/vendor/onboarding/requirements/NP?vendor_type=COMPANY`.
For a Nepal company the `200` response is:

```json
{
  "country_code": "NP",
  "vendor_type": "COMPANY",
  "policy_version": 1,
  "terms_version": "dev-1",
  "requirements": {
    "source": "SUKILO_COMPANY_CHECKLIST",
    "fields": {
      "business_registration_no": "Company registration number",
      "tax_registration_no": "Permanent Account Number (PAN)",
      "vat_registration_no": "VAT registration number",
      "business_address": "Registered business address"
    },
    "documents": {
      "REGISTRATION": "Company registration certificate",
      "TAX": "Permanent Account Number (PAN) registration evidence",
      "OWNER_ID": "Owner or director citizenship ID or passport",
      "BANK": "Company bank proof showing the account holder and account details"
    },
    "owner_id_kinds": ["CITIZENSHIP_ID", "PASSPORT"],
    "document_expiry_required": [],
    "vat_registration": null,
    "recheck_on_approval": false,
    "notes": []
  }
}
```

Keep the returned `policy_version` and `terms_version` for submission.
`dev-1` is the existing development terms identifier, not approved launch terms.
For Vietnam, `tax_registration_no` refers to MST; for Cambodia it refers to
TIN. These are Sukilo's supplied company checklist rules, not a statement
that every local business is legally required to register for VAT. UAE sellers
use a separate licensing checklist (see below). Individual and sole-trader
policies in Nepal, Vietnam, and Cambodia retain their baseline.

Sign in and call `POST /api/v1/vendor/applications` with the bearer header:

```json
{
  "country_code": "NP",
  "legal_name": "Demo Trading Pvt. Ltd.",
  "display_name": "Demo Trading",
  "vendor_type": "COMPANY"
}
```

`legal_name` is the registered business name; `display_name` is the marketplace
name. `vendor_type` is `COMPANY`, `INDIVIDUAL`, or `SOLE_TRADER`. Omit
`vendor_id` when creating a new seller organization. Include an owned
`vendor_id` to apply in another country under that organization. `201` returns
both `vendor_id` (the organization) and `vendor_country_id` (this application),
`onboarding_status: "DRAFT"`, `version`, and both publishing/payout flags off.
**Copy `vendor_country_id` and `version`**, not `vendor_id`, for the next call.

## 6. Save the private details and upload the evidence

Call `PUT /api/v1/vendor/applications/{vendor_country_id}/business-details`
with the bearer header:

```json
{
  "expected_version": 1,
  "business_registration_no": "DEMO-REG-123",
  "tax_registration_no": "DEMO-PAN-123",
  "vat_registration_no": "DEMO-VAT-123",
  "business_address": "Example Street, Kathmandu, Nepal"
}
```

`expected_version` comes from the current application or private detail
response. A stale version returns `409`; reload before editing. A `200`
returns those four values and the new `version`. The request replaces the
details, so omitted or `null` fields are cleared. The owning applicant or a
reviewer authorized for the application country can read these fields using
`GET` on the same URL.

For each document listed in the checklist, call
`POST /api/v1/vendor/applications/{vendor_country_id}/documents` with the
seller's bearer token and the application ID from Step 5.

1. In Swagger, click **Try it out**. The request uses `multipart/form-data`.
2. Under `file`, click **Choose File** and select one non-empty file, up to
   10 MiB. Do not convert it to Base64.
3. Set `document_type` to the checklist entry for that file. For example, for
   a Nepal company owner's passport set `document_type` to `OWNER_ID` and
   `owner_id_kind` to `PASSPORT`. Another supported kind is `CITIZENSHIP_ID`.
4. Leave `owner_id_kind` unset for all other documents. Send `expires_at` only
   when applicable or required by the checklist. `document_number` is optional
   and masked if present; never enter a bank account number there.
5. Click **Execute**. Repeat for each remaining document, such as
   `REGISTRATION`, `TAX`, and `BANK` for a Nepal company.

Frontend clients can send the selected file and these fields as browser
`FormData`. Let the browser set `Content-Type` and the multipart boundary.
This endpoint accepts only multipart requests; JSON returns `415`.

`201` returns `vendor_document_id`, `document_type`, `owner_id_kind`, and
`verification_status: "PENDING"`. It does not return the file or storage key.
Authorized users can download the evidence at
`GET /api/v1/vendor/applications/{vendor_country_id}/documents/{vendor_document_id}/content`.
New files survive API restarts. Configure a stable
`VENDOR_DOCUMENT_ENCRYPTION_KEY` before handling real evidence; production
uploads/downloads require it. A metadata row from the old in-memory adapter
does not recreate a lost file; re-upload it if it is needed for review.

## 7. Submit the application

After acceptance of the seller terms, call
`POST /api/v1/vendor/applications/{vendor_country_id}/submit` with the bearer
header and the values from Step 5:

```json
{
  "terms_version": "dev-1",
  "policy_version": 1
}
```

`200` returns the application with `onboarding_status: "SUBMITTED"`,
`onboarding_policy_version: 1`, `selling_enabled: false`, and
`payout_enabled: false`. On `VENDOR_EVIDENCE_INCOMPLETE` (`422`), use the
returned missing field/document names to complete Steps 5–6. On a stale
policy (`409`), fetch the checklist again. Submission grants no seller role.
One country's approval does not grant selling or payout access in another.
The existing country review, verified payout, and storefront activation
steps still apply.

## UAE: follow the licensing checklist

1. Call `GET /api/v1/vendor/onboarding/requirements/AE?vendor_type=COMPANY`.
   Choose `COMPANY`, `SOLE_TRADER`, or `INDIVIDUAL` to match the seller. All
   three require a licence covering the proposed online selling activity;
   the company checklist also requires company bank proof. Copy the
   `policy_version` and `terms_version` from this response.
2. Create the draft as in Step 5 with `"country_code": "AE"`. Copy its
   `vendor_country_id` and `version`.
3. Use `PUT /api/v1/vendor/applications/{vendor_country_id}/business-details`
   to save the private licensing details. Example for a non-VAT-registered
   mainland seller:

   ```json
   {
     "expected_version": 1,
     "business_registration_no": "DEMO-AE-123",
     "business_address": "Example office, Dubai, UAE",
     "licensing_jurisdiction": "MAINLAND",
     "licensing_authority": "Dubai Department of Economy and Tourism",
     "vat_registered": false
   }
   ```

   Use `FREE_ZONE` and the issuing free-zone authority for a free-zone
   licence. `vat_registered` must be a JSON boolean. If `true`, send
   `vat_registration_no` as a string containing the 15 digits of the UAE
   TRN, without spaces or dashes. If `false`, leave that number out. The
   API checks the format, not whether the number belongs to the seller.
4. Upload `REGISTRATION` for the trade or e-commerce licence and `OWNER_ID`
   for the owner or authorized signatory. For `OWNER_ID`, send
   `owner_id_kind: "EMIRATES_ID"` or `"PASSPORT"`. Both uploads require a
   future `expires_at` timestamp with a timezone. For example, in the
   multipart form choose the licence PDF in `file`, set `document_type` to
   `REGISTRATION`, and set `expires_at` to the document's expiry, such as
   `2027-12-31T23:59:59+04:00`.

   For a company, also upload `BANK` proof in the company's legal name. If
   `vat_registered` is `true`, upload the FTA VAT certificate as `TAX`.
   If it is `false`, the API does not require the certificate.
5. Submit with the checklist and terms versions from Step 1. This does
   not enable selling. The backend checks the submitted evidence and
   expiry again before approval. An application previously submitted under
   the baseline checklist has to be returned for updates and resubmitted.
   The reviewer verifies the actual licence, allowed activity, identity,
   any necessary authorizations, and VAT evidence where applicable. A
   free-zone licence alone is not proof of permission to sell on the UAE
   mainland.

The [UAE Government e-commerce guidance](https://u.ae/en/information-and-services/business/managing-and-growing-your-business/ecommerce)
describes licensing and mainland/free-zone rules. The
[Federal Tax Authority](https://tax.gov.ae/en/services/vat.registration.aspx)
says UAE-resident businesses must register when taxable supplies and imports
exceed AED 375,000 in the previous 12 months or are expected to exceed it in
the next 30 days; voluntary registration can apply above AED 187,500.
Non-resident sellers can have a registration obligation below the resident
threshold, unless another UAE party is responsible for settling the VAT.
Selecting `false` records the applicant's declaration; it does not determine
VAT liability. The uploaded identity and company bank proof are Sukilo's
onboarding checks, informed by practices such as
[Amazon UAE seller registration](https://sell.amazon.ae/sell) and
[noon seller documentation](https://supportagent.noon.partners/portal/en/kb/articles/documents-required-to-sell-on-noon).

### Policy sources and scope

The product specification's seller onboarding section and the database
specification's market/vendor sections define the country-scoped design.
The supplied checklist defines the three company variants above. Official
terminology references: Nepal [OCR](https://ocr.gov.np/pages/registration/)
and [IRD](https://taxpayerportalb.ird.gov.np/); Vietnam
[business registry](https://dangkykinhdoanh.gov.vn/en/Pages/QA.aspx) and
[tax agency](https://www.gdt.gov.vn/wps/portal/home); Cambodia
[registration portal](https://registrationservices.gov.kh/home-en/) and
[tax agency](https://www.tax.gov.kh/en/document-form); UAE
[licensing](https://u.ae/en/information-and-services/business/doing-business/doing-business-on-the-mainland)
and [VAT registration](https://tax.gov.ae/en/services/vat.registration.aspx).
These sources do not replace Sukilo's country-policy approval. The migration
does not seed tax rates, exchange rates, geography, or enable checkout without
approved data for those features.
