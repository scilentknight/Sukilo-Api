# Country Admin onboarding

## Before testing

1. Run `uv run alembic upgrade head`.
2. Use an account with an active global `SUPER_ADMIN` assignment, or run the
   [offline bootstrap command](#create-the-first-super-admin) to create it.
3. Configure `COUNTRY_ADMIN_DOCUMENT_ENCRYPTION_KEY` with a stable Fernet key.
   Keep it separate from the seller document key and keep it available for
   reading previously uploaded evidence.
4. Configure SMTP for real delivery. In local development without SMTP, open
   the latest `*-staff-invitation.eml` in `data/outbox`. The email contains a
   one-time link, never a password. `COUNTRY_ADMIN_SETUP_URL` is the admin web
   setup page; it defaults to `FRONTEND_URL` plus `/admin/country-admin/setup`
   and must use HTTPS in production. No web setup page is included in this
   backend change. To test in Swagger, copy the values from the link fragment
   directly into the accept request.
5. With `APP_ENV=development`, the migration automatically activates the
   starter checklists for Nepal (`NP`), UAE (`AE`), Vietnam (`VN`), and
   Cambodia (`KH`) if those markets don't already have a Country Admin policy.
   No pgAdmin step is needed on a fresh development database. The migration
   preserves existing policies, including drafts.

Outside development, an operator must publish an approved, effective
`ACTIVE` policy before inviting anyone. For example, to publish the first
Nepal policy, replace `<super-admin-user-id>` with the UUID from the Super
Admin's `GET /api/v1/me` response. For an existing policy, use the next
version so that earlier invitations retain their original checklist.

```sql
INSERT INTO market.country_policy
    (country_id, policy_type, version, payload, effective_from, status, created_by)
SELECT country_id, 'COUNTRY_ADMIN_ONBOARDING', 1,
       '{"one_of":[{"code":"IDENTITY","label":"Provide one Nepali identity document","options":[
           {"code":"NP_CITIZENSHIP_CERTIFICATE","label":"Nepali Citizenship Certificate"},
           {"code":"NP_NATIONAL_ID","label":"Nepal National Identity Card (NID)"},
           {"code":"NP_PASSPORT","label":"Valid Nepali passport"}
       ]}]}'::jsonb,
       now(), 'ACTIVE', '<super-admin-user-id>'::uuid
FROM market.country
WHERE code = 'NP' AND status = 'ACTIVE';
```

## Create the first Super Admin

After running the migrations, use the offline command with an email address
whose ownership you have verified. For example:

```shell
uv run python -m app.commands.create_super_admin --verified-email admin@example.com --first-name Asha --last-name Sharma --approval-reference OPS-123
```

The command prompts privately for the password and confirmation. `--phone`
is optional. It creates a new account and records the approval reference in
the database. It assigns only `SUPER_ADMIN` with `GLOBAL` scope: no country,
vendor, or staff role is needed. It refuses to modify an existing account or
create a second active Super Admin.

Use the privileged database connection that runs migrations, not the web
runtime role. In local development the command uses `DATABASE_URL` unless
`SUPER_ADMIN_BOOTSTRAP_DATABASE_URL` is set. In production, the explicit
offline connection is required. After creation, sign in with
`POST /api/v1/admin/super-admin/login`.

## Country evidence policies

`GET /api/v1/admin/country-admin-onboarding/requirements/{country_code}` requires
an active Super Admin. It reads a `COUNTRY_ADMIN_ONBOARDING` policy from the
country registry and returns its ID, version, and evidence checklist. An
inactive market, missing effective policy, or invalid checklist returns `404`.
A policy in `DRAFT` or `APPROVED` does not become effective until it is `ACTIVE`
and its effective start time has arrived.

The policy payload supports two kinds of requirements:

- `documents`: provide every listed document.
- `one_of`: provide one accepted document from each group's `options`. For
  example, Nepal's identity group can be satisfied by citizenship, NID, or
  passport alone.

Document entries have a unique `code`, a `label`, and an optional
`document_number_required` boolean that defaults to `false`. Existing policies
with only `documents` still work.

`GET /api/v1/admin/countries/{country_code}/overview` returns seller
application, category, and published-offer counts for one market. Super Admins
may select any registered market; Country Admins can only select a market with
their active `COUNTRY_ADMIN` assignment. Global dashboard routes are
Super Admin-only. Country-scoped role management is unchanged.

## Country evidence proposals

The [starter policy payloads](country-admin-policy-drafts.json) are active
defaults in fresh development databases, and proposals for production
review. The official sources below confirm the document types; they do not
prescribe Sukilo's internal appointment rules.

- **Nepal (`NP`):** One of a Nepali Citizenship Certificate, Nepal National
  Identity Card (NID), or valid Nepali passport. A citizenship or NID number by
  itself is not a document. Sources: [National ID department](https://donidcr.gov.np/pages/abboyed-asked-questions--rational-identity-10/),
  [citizenship issuance](https://daotanahu.moha.gov.np/en/page/new-citizenship),
  and [Department of Passports](https://nepalpassport.gov.np/en/process/process-40).
- **UAE (`AE`):** Valid Emirates ID for a UAE citizen or resident. This is
  personal identity evidence, not a seller trade licence or work permit.
  Source: [UAE Government — Emirates ID](https://u.ae/en/information-and-services/visa-and-emirates-id/emirates-id/).
- **Vietnam (`VN`):** One of a valid Vietnamese identity card (Thẻ căn cước)
  or a valid Vietnamese passport. A legacy CCCD is accepted until its printed
  expiry; the older CMND ceased to be valid on 1 January 2025. Sources:
  [Ministry of Public Security — Article 46 transition](https://mps.gov.vn/chinh-sach-phap-luat/bai-viet/mot-so-noi-dung-nguoi-dan-can-biet-khi-luat-can-cuoc-chinh-thuc-co-hieu-luc-d1-t1420)
  and [ordinary passports](https://e-services.mps.gov.vn/bocongan/tintuc/chitiet?matin=42).
- **Cambodia (`KH`):** One of a valid Cambodian national identity card or
  a valid Cambodian passport. Cambodia's Ministry of Interior describes
  indefinite validity for Khmer national ID cards issued to people aged 60
  and above, so a missing expiry date alone is not grounds for rejection.
  Sources: Ministry of Interior guidance on
  [national ID cards](https://www.interior.gov.kh/news/kz6gG93qeJ94) and
  [ordinary passports](https://interior.gov.kh/en/news/fdCdok0nMCcI).

### Work eligibility is a separate check

These are identity checklists, not hiring rules. If the appointment involves
local employment, confirm any work authorization separately for the actual
candidate and employment arrangement. Do not apply a citizen-only checklist
to foreign candidates by default. Official starting points:

- **Nepal:** [Labour Act, 2074, Chapter 6](https://www.moljpa.gov.np/public/uploads/9b35c290-0260-48c8-9c06-0d5e6d68f522.pdf)
  covers labour permits and exceptions for foreign workers.
- **UAE:** [UAE Government — work permits](https://u.ae/en/information-and-services/jobs/Sector-of-employment/employment-in-the-private-sector/work-permits)
  distinguishes permits by employment arrangement, including permits for family-sponsored residents.
- **Vietnam:** [Decree 219/2025/NĐ-CP](https://congbaocdn.chinhphu.vn/CongBaoCP/VanBan/2025/8/45798/58141-1-20251073-1074219-2025-nd-cp.pdf)
  covers foreign workers' work permits and exemptions. A passport can identify
  the candidate but does not establish an exemption.
- **Cambodia:** [Ministry of Labour — Foreign Workers Centralized Management System](https://fwcms.mlvt.gov.kh/)
  handles foreign-worker quotas and work permits. The passport option above
  is for Cambodian identity, not proof of foreign-worker eligibility.

The drafts do not require retyping a document number.

## Test the flow in Swagger

### 1. Sign in as Super Admin and create the invitation

Run `POST /api/v1/admin/super-admin/login`. Send `identifier` (the registered
email or verified phone) and `password`. `device_id` and `device_name` are
optional. Super Admin sign-in is global and does not take a country code.
The endpoint returns `200`
with `access_token`, `token_type`, and `csrf_token`. Paste `access_token` into
Swagger's **SukiloBearer** authorization. `GET /api/v1/access/me` should return
`SUPER_ADMIN` in `roles`.

Run `GET /api/v1/admin/country-admin-onboarding/requirements/NP` to confirm that
the selected country has an effective checklist. Then run
`POST /api/v1/admin/country-admin-onboarding/applications` with:

```json
{
  "first_name": "Asha",
  "last_name": "Sharma",
  "email": "asha@example.com",
  "phone_e164": "+9779801234567",
  "country_code": "NP"
}
```

Expect `201` with `application_id`, `user_id`, and `status: "INVITED"`.
Save the `application_id` for review. The invitation expires after 24 hours.
There is no secret in the response. To replace an unaccepted link, use
`POST /api/v1/admin/country-admin-onboarding/applications/{application_id}/resend-invitation`.
Wait at least one minute between sends.

### 2. Accept the invitation as the nominee

Run `POST /api/v1/admin/country-team/onboarding/accept` with
`application_id` and `invitation_token` from the email link, and `new_password`
chosen by the nominee. Expect `200` with `onboarding_token`, `expires_at`, and
`application_id`. Paste `onboarding_token` into **CountryOnboardingToken**,
not **SukiloBearer**. This token cannot access the admin dashboard.

To resume later, run `POST /api/v1/admin/country-team/login` with the work email
as `identifier`, the chosen `password`, and the invitation's `country_code`
(for example, `NP`). Device details are optional. Before approval, the response
has `session_type: "onboarding"`, `application_status`, and a fresh
`onboarding_token` that replaces the previous token. Use it with
**CountryOnboardingToken** to show the checklist or review decision, never to
open the admin dashboard.

### 3. Upload and submit evidence as the nominee

In Swagger, use **Country Admin & Staff — My Application**.

1. Run `GET /api/v1/admin/country-team/onboarding/me` to read the
   checklist version pinned to this appointment.
2. Run `POST /api/v1/admin/country-team/onboarding/documents` using
   `multipart/form-data`. Choose a `file` (PDF, JPEG, or PNG, up to 10 MiB)
   and set `document_code` to a code in the checklist, e.g. `NP_NATIONAL_ID`.
   Set `expires_on` to `YYYY-MM-DD` when the document shows an expiry date.
   Omit `document_number` unless the checklist specifically requires it.
   Expect `201` with `document_id` and metadata, not the document bytes.
3. Run `POST /api/v1/admin/country-team/onboarding/submit` without a
   request body. Expect `200`, `status: "SUBMITTED"`, and `submission_revision: 1`
   on the first submission. If the checklist is incomplete, expect `409`
   `ADMIN_EVIDENCE_INCOMPLETE`. Submitted evidence cannot be edited unless the
   Super Admin requests corrections.

### 4. Review as Super Admin

Use the Super Admin's **SukiloBearer** token:

- `GET /api/v1/admin/country-admin-onboarding/applications?country_code=NP&status=SUBMITTED`
  lists the review queue. Both filters are optional; `limit` defaults to 25.
- `GET /api/v1/admin/country-admin-onboarding/applications/{application_id}`
  returns the exact submission revision and its document IDs.
- `GET /api/v1/admin/country-admin-onboarding/applications/{application_id}/documents/{document_id}`
  downloads a submitted document. Review the document itself for identity and
  validity; the upload checks are not a government verification service.

Run `POST /api/v1/admin/country-admin-onboarding/applications/{application_id}/decision`
with `submission_revision` and one of these `decision` values:

- `CORRECTIONS_REQUIRED`: include a `reason` describing what to fix. The
  nominee sees it in `/api/v1/admin/country-team/onboarding/me`, replaces the relevant evidence, and
  submits a new revision. Unchanged evidence carries forward.
- `REJECTED`: include a `reason`. Access remains restricted. The nominee can
  read the reason, upload corrected evidence, and submit a new revision from
  the same account. A replacement invitation is also available if needed.
- `APPROVED`: send a fresh `X-Step-Up-Grant` as described below. Approval activates
  the staff account and grants `COUNTRY_ADMIN` only in the invited country.

To approve, run `POST /api/v1/auth/step-up/request` with the Super Admin's
`password`, `locale_code` (e.g. `en-NP`), and
`action_class: "iam.assignment.grant"`. Then run `POST /api/v1/auth/otp/verify`
with the returned `challenge_id`, emailed `code`, `purpose: "STEP_UP"`, and the
same `action_class`. Copy the returned `grant` to `X-Step-Up-Grant`. The
decision request for the first revision is:

```json
{
  "submission_revision": 1,
  "decision": "APPROVED"
}
```

Expect `200` with `status: "APPROVED"` and the recorded review decision.
A stale revision returns `409`. Use a new grant if the old grant is expired
or already used.

### 5. Sign in as the approved Country Admin

Sign in again using the same endpoint and credentials. Approval invalidates the
onboarding token. The login now returns `session_type: "admin"` and sets the
staff session cookies. Use the returned `access_token` as **SukiloBearer** to
open the dashboard. For a Nepal appointment,
`GET /api/v1/admin/countries/NP/overview` is allowed and the same request for
`AE` is forbidden. Staff accounts do not use the customer or seller login.
Both `/api/v1/admin/super-admin` and `/api/v1/admin/country-admin` have their
own `/token/refresh` and `/logout` routes; use the cookies from that login,
the returned `csrf_token` as `X-CSRF-Token`, and an allowed browser origin.

### 6. Invite, review, and manage country staff

Sign in as the Country Admin for the market. In Swagger, open
**Country Admin — Review Staff Applications** and use
`/api/v1/admin/countries/{country_code}/staff/applications`.
To invite someone, submit their first name, last name, work email, and phone
number. The URL determines the country. Set `role_code` to the required
staff role; it defaults to `COUNTRY_OPERATIONS` for existing callers:

- `COUNTRY_OPERATIONS`: seller application review and decisions.
- `COUNTRY_CATALOG_MODERATOR`: category enablement, brand review, and product moderation.
- `COUNTRY_FINANCE`: verification of seller payout destinations, not releasing funds.
- `COUNTRY_MARKETING` and `MODERATOR_SUPPORT`: distinct roles with no operational permissions yet.

The staff nominee follows the same setup, login, and document submission steps
above. The invitation uses that market's active identity checklist. The Country
Admin can list applications, resend an unaccepted invitation, and review or
download submitted evidence for their own market. Request corrections or reject
with a reason. To approve, request and verify a fresh step-up code as the
Country Admin with `action_class: "iam.assignment.grant"` and send the returned
`grant` as `X-Step-Up-Grant` with the submitted revision.

After approval, the nominee signs in again at the same country staff login.
The response contains the assigned `role_code` and a normal session.
Use `PATCH /api/v1/admin/countries/{country_code}/staff/applications/{application_id}/role`
with the new `role_code`, a `reason`, and a fresh `iam.assignment.grant` step-up
grant to replace the role of approved staff. The staff member signs in again to
use the new role. Staff onboarding and Country Admin dashboards remain
restricted to Country Admins.

Existing `COUNTRY_OPERATIONS` appointments keep seller review access. To
delegate catalog moderation or payout-account verification, assign the
corresponding specialized role.

### 7. Review marketplace records

Country Admins select their assigned market with `country_code` when browsing
vendors, seller applications, categories, brands, products, and offers in
Swagger's Admin sections. An unfiltered view remains available to Super Admin.
Product moderation applies only to the product's submission in the selected
market. Country Admins can publish eligible offers in that market, using a
fresh step-up grant. Shared catalog settings and global customer records remain
Super Admin operations.

The seller review endpoints accept a Country Admin or Country Operations grant
for the seller application's market. Use a fresh step-up grant for the relevant
action. Rejected sellers can read `review_reason`, correct their details or
evidence, and resubmit using the active checklist and terms.

### 8. Manage account sessions

The Super Admin, Country staff, and Vendor authentication sections each offer
session listing, revocation of a selected session, and revoke-all. Session
controls affect only the authenticated account. Super Admin uses the same
underlying account as customer authentication, so revoke-all also signs out
that account's customer sessions. With `keep_current: true`, refresh the
current session to get a new access token.

Existing clients can continue using `/api/v1/admin/country-staff/...` or
`/api/v1/admin/country-admin/...` where previously supported. The former nominee
paths under `/api/v1/admin/country-admin-onboarding/nominee/...` also stay
available. Swagger lists the canonical `/api/v1/admin/country-team` routes.
Super Admin and Country Admin review URLs are unchanged.
