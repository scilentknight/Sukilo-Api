"""Verify signup and seller country onboarding against a migrated database."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.database import get_db
from app.modules.access.bootstrap import configure_access
from app.modules.customers.bootstrap import configure_customers
from app.modules.identity.bootstrap import build_identity_application_factory
from app.modules.identity.mail import DevelopmentOutboxSender
from app.modules.identity.passwords import PasswordHasher
from app.modules.market.repository import DatabaseCountryReader
from tests.integration.vendor.test_vendor_repository import (
    _alembic,
    _create_temporary_database,
    _drop_database,
)
from tests.password_fixtures import make_test_password

API = "/api/v1"
PASSWORD = make_test_password()
LEGACY_OWNER_ID = uuid4()
LEGACY_STAFF_ID = uuid4()
LEGACY_VENDOR_ID = uuid4()
LEGACY_APPLICATION_ID = uuid4()


def _seed_legacy_seller(engine: Engine) -> None:
    password_hash = PasswordHasher().hash_password(PASSWORD)
    with engine.begin() as connection:
        accounts = (
            (LEGACY_OWNER_ID, "legacy-owner@example.com"),
            (LEGACY_STAFF_ID, "legacy-staff@example.com"),
        )
        connection.execute(text("""
            INSERT INTO iam.user_account (user_id, email, password_hash, email_verified_at, status)
            VALUES (:user_id, :email, :password_hash, now(), 'ACTIVE')
        """), [{"user_id": user_id, "email": email, "password_hash": password_hash}
               for user_id, email in accounts])
        country_id = connection.scalar(text("SELECT country_id FROM market.country WHERE code = 'NP'"))
        parameters = {
            "vendor_id": LEGACY_VENDOR_ID, "owner": LEGACY_OWNER_ID, "staff": LEGACY_STAFF_ID,
            "country_id": country_id, "application_id": LEGACY_APPLICATION_ID,
        }
        connection.execute(text("""
            INSERT INTO vendor.vendor (
                vendor_id, legal_name, display_name, vendor_type, registration_country_id, created_by_user_id
            ) VALUES (:vendor_id, 'Legacy Seller', 'Legacy Seller', 'COMPANY', :country_id, :owner)
        """), parameters)
        connection.execute(text("""
            INSERT INTO vendor.vendor_country (vendor_country_id, vendor_id, country_id)
            VALUES (:application_id, :vendor_id, :country_id)
        """), parameters)
        connection.execute(text("""
            INSERT INTO vendor.vendor_member (vendor_member_id, vendor_id, user_id, status, accepted_at)
            VALUES (gen_random_uuid(), :vendor_id, :staff, 'ACTIVE', now())
        """), parameters)
        connection.execute(text("""
            INSERT INTO iam.user_role_assignment (
                assignment_id, user_id, role_id, scope_type, scope_id, country_id, vendor_id, created_by
            )
            SELECT gen_random_uuid(), :staff, role_id, 'VENDOR', :vendor_id, :country_id, :vendor_id, :owner
            FROM iam.role WHERE code = 'VENDOR_STAFF'
        """), parameters)


class Clock:
    """Advance the request time without waiting for OTP expiry."""

    def __init__(self) -> None:
        """Start the clock after the policy migrations."""
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        """Return the current test time."""
        return self.now

    def advance(self, seconds: int) -> None:
        """Advance the test time by the given duration."""
        self.now += timedelta(seconds=seconds)


@pytest.fixture(scope="module")
def market_database() -> Iterator[Engine]:
    """Upgrade an existing database with a legacy account and clean it up."""
    database_url = _create_temporary_database()
    if database_url is None:
        pytest.skip("Configured PostgreSQL database is unavailable.")
    engine = create_engine(database_url)
    try:
        _alembic(database_url, "upgrade", "20261028_0041")
        with engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO iam.user_account (user_id, email) VALUES (:id, 'legacy@example.com')
            """), {"id": uuid4()})
        _alembic(database_url, "upgrade", "20261206_0046")
        _alembic(database_url, "downgrade", "20261028_0041")
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT to_regnamespace('market')")) is None
            assert connection.scalar(text("""
                SELECT count(*) FROM iam.user_account WHERE email = 'legacy@example.com'
            """)) == 1
        _alembic(database_url, "upgrade", "20261206_0046")
        _seed_legacy_seller(engine)
        _alembic(database_url, "upgrade", "head")
        yield engine
    finally:
        engine.dispose()
        _drop_database(database_url)


@pytest.fixture()
def client_and_clock(
    market_database: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, Clock]]:
    """Run the real API routes without external mail, vector, or Redis services."""
    monkeypatch.setattr(settings, "VENDOR_DOCUMENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    allowed_settings = settings.model_copy(update={
        "APP_ENV": "development", "REDIS_URL": None, "AUTH_DIGEST_PEPPER_REFERENCE": None,
        "JWT_PRIVATE_KEY_REFERENCE": None, "JWT_PUBLIC_KEY_SET": {}, "JWT_ACTIVE_KEY_ID": None,
        "OTP_TTL_SECONDS": 300, "OTP_MAX_ATTEMPTS": 5, "OTP_RESEND_COOLDOWN_SECONDS": 30,
    })
    app = FastAPI()
    app.include_router(api_router, prefix=API)
    clock = Clock()
    builder = build_identity_application_factory(
        allowed_settings, countries=DatabaseCountryReader,
        notifications=DevelopmentOutboxSender(tmp_path),
    )
    builder.clock = clock
    app.state.identity_application_factory = builder
    configure_access(app, allowed_settings)
    configure_customers(app, allowed_settings)
    def get_test_db() -> Iterator[Session]:
        """Yield one transaction-scoped session per request."""
        with Session(market_database) as db:
            yield db
    app.dependency_overrides[get_db] = get_test_db
    with TestClient(app, base_url="https://testserver") as client:
        yield client, clock


def _register(
    client: TestClient, email: str, *, vendor: bool, password: str = PASSWORD,
) -> dict[str, str]:
    path = "/vendor/register" if vendor else "/auth/register"
    response = client.post(API + path, json={
        "first_name": " Aayush ", "last_name": "Sharma", "email": email,
        "password": password, "password_confirmation": password,
        "country_code": "NP", "locale_code": "en-NP",
    })
    assert response.status_code == 202, response.text
    return response.json()


def _verify(
    client: TestClient, challenge: dict[str, str], purpose: str, *, vendor: bool = False,
) -> Response:
    portal = "vendor" if vendor else "auth"
    return client.post(f"{API}/{portal}/otp/verify", json={
        "challenge_id": challenge["challenge_id"], "purpose": purpose,
        "code": challenge["dev_code"],
    })


def _login(
    client: TestClient, email: str, password: str = PASSWORD, *, vendor: bool = False,
) -> dict[str, str]:
    path = "/vendor/login" if vendor else "/auth/login"
    response = client.post(API + path, json={
        "identifier": email, "password": password, "country_code": "NP",
    })
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_market_registry_and_effective_country_checklists(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine,
) -> None:
    """Return registered countries, country-specific tax labels, and valid legacy data."""
    client, _ = client_and_clock
    response = client.get(API + "/market/countries")
    assert response.status_code == 200
    assert {row["code"]: row["phone_country_code"] for row in response.json()} == {
        "NP": "+977", "AE": "+971", "VN": "+84", "KH": "+855",
    }
    assert all(not row["checkout_enabled"] for row in response.json())
    for code, tax in (("NP", "PAN"), ("VN", "MST"), ("KH", "TIN")):
        policy = client.get(f"{API}/vendor/onboarding/requirements/{code}?vendor_type=COMPANY")
        assert policy.status_code == 200, policy.text
        assert tax in policy.json()["requirements"]["fields"]["tax_registration_no"]
    for vendor_type in ("COMPANY", "INDIVIDUAL", "SOLE_TRADER"):
        uae = client.get(f"{API}/vendor/onboarding/requirements/AE?vendor_type={vendor_type}")
        assert uae.status_code == 200
        checklist = uae.json()
        assert checklist["policy_version"] == 2
        requirements = checklist["requirements"]
        assert requirements["source"] == "SUKILO_UAE_LICENSING_CHECKLIST"
        assert "REGISTRATION" in requirements["documents"]
        assert "EMIRATES_ID" in requirements["owner_id_kinds"]
        assert requirements["vat_registration"]["number_digits"] == 15
        assert "REGISTRATION" in requirements["document_expiry_required"]
    with market_database.connect() as connection:
        assert connection.execute(text("""
            SELECT first_name, last_name FROM iam.user_account WHERE email = 'legacy@example.com'
        """)).one() == (None, None)


def test_registration_resend_cannot_reset_failed_attempts(
    client_and_clock: tuple[TestClient, Clock],
) -> None:
    """Require the cooldown and keep the five-minute lock across newly sent codes."""
    client, clock = client_and_clock
    challenge = _register(client, "lock@example.com", vendor=False)
    resent = {"challenge_id": challenge["challenge_id"], "purpose": "REGISTER"}
    early = client.post(API + "/auth/otp/resend", json=resent)
    assert early.status_code == 429
    assert early.headers["Retry-After"] == "30"
    for _ in range(3):
        wrong = challenge | {"dev_code": "000000" if challenge["dev_code"] != "000000" else "111111"}
        assert _verify(client, wrong, "REGISTER").status_code == 400
    clock.advance(30)
    resend = client.post(API + "/auth/otp/resend", json=resent)
    assert resend.status_code == 202, resend.text
    newer = resend.json()
    assert newer["challenge_id"] != challenge["challenge_id"]
    assert _verify(client, challenge, "REGISTER").status_code == 400
    wrong = newer | {"dev_code": "000000" if newer["dev_code"] != "000000" else "111111"}
    for _ in range(2):
        assert _verify(client, wrong, "REGISTER").status_code == 400
    locked = _verify(client, newer, "REGISTER")
    assert locked.status_code == 429
    assert locked.headers["Retry-After"] == "300"
    clock.advance(300)
    assert _verify(client, newer, "REGISTER").status_code == 400
    final = client.post(API + "/auth/otp/resend", json=resent | {"challenge_id": newer["challenge_id"]})
    assert final.status_code == 202, final.text
    assert _verify(client, final.json(), "REGISTER").status_code == 200


def test_registration_does_not_echo_passwords_on_invalid_input(
    client_and_clock: tuple[TestClient, Clock],
) -> None:
    """Keep passwords and confirmation values out of the 422 response."""
    client, _ = client_and_clock
    wrong_confirmation = PASSWORD + "a"
    response = client.post(API + "/vendor/register", json={
        "first_name": "Aayush", "last_name": "Sharma", "email": "invalid@example.com",
        "country_code": "NP", "locale_code": "en", "password": PASSWORD,
        "password_confirmation": wrong_confirmation,
    })
    assert response.status_code == 422
    assert PASSWORD not in response.text and wrong_confirmation not in response.text


def test_seller_and_customer_credentials_are_independent(
    client_and_clock: tuple[TestClient, Clock],
) -> None:
    """Keep passwords and account IDs distinct even when emails match."""
    client, _ = client_and_clock
    email = "shared@example.com"
    customer_challenge = _register(client, email, vendor=False)
    assert _verify(client, customer_challenge, "REGISTER").status_code == 200
    buyer_headers = _login(client, email)
    buyer_profile = client.get(API + "/me", headers=buyer_headers).json()
    buyer_login = {"identifier": email, "password": PASSWORD, "country_code": "NP"}
    assert client.post(API + "/vendor/login", json=buyer_login).status_code == 401
    assert client.post(API + "/vendor/applications", headers=buyer_headers, json={
        "country_code": "NP", "legal_name": "Example Pvt Ltd",
        "display_name": "Example", "vendor_type": "COMPANY",
    }).status_code == 403
    forgot = {"email": email, "country_code": "NP", "locale_code": "en"}
    assert "dev_code" not in client.post(API + "/vendor/password/forgot", json=forgot).json()
    seller_password = make_test_password()
    challenge = _register(client, email, vendor=True, password=seller_password)
    assert _verify(client, challenge, "REGISTER").status_code == 400
    assert _verify(client, challenge, "RESET", vendor=True).status_code == 400
    verified = _verify(client, challenge, "REGISTER", vendor=True)
    assert verified.json() == {"verified": True, "grant": None}
    seller_headers = _login(client, email, seller_password, vendor=True)
    profile = client.get(API + "/me", headers=seller_headers)
    assert profile.status_code == 200, profile.text
    assert profile.json()["full_name"] == "Aayush Sharma"
    assert profile.json()["user_id"] != buyer_profile["user_id"]
    assert client.post(API + "/auth/login", json=buyer_login | {"password": seller_password}).status_code == 401
    seller_login = client.post(API + "/vendor/login", json={
        "identifier": email, "password": seller_password, "country_code": "NP",
    })
    assert seller_login.status_code == 200
    assert f"{settings.AUTH_COOKIE_NAME}_vendor=" in seller_login.headers["set-cookie"]
    assert "Path=/api/v1/vendor" in seller_login.headers["set-cookie"]
    recovery = client.post(API + "/vendor/password/forgot", json=forgot)
    assert recovery.status_code == 202
    assert _verify(client, recovery.json(), "RESET").status_code == 400
    grant = _verify(client, recovery.json(), "RESET", vendor=True).json()["grant"]
    new_password = make_test_password()
    reset_payload = {"grant": grant, "new_password": new_password, "locale_code": "en"}
    assert client.post(API + "/auth/password/reset", json=reset_payload).status_code == 400
    assert client.post(API + "/vendor/password/reset", json=reset_payload).status_code == 200
    assert client.post(API + "/vendor/password/reset", json=reset_payload).status_code == 400
    assert client.get(API + "/me", headers=buyer_headers).status_code == 200
    assert _login(client, email)
    assert _login(client, email, new_password, vendor=True)


def test_browser_sessions_refresh_and_log_out_independently(
    client_and_clock: tuple[TestClient, Clock],
) -> None:
    """Keep the other portal's cookie and session when refreshing or signing out."""
    client, _ = client_and_clock
    email = "two-portals@example.com"
    assert _verify(client, _register(client, email, vendor=False), "REGISTER").status_code == 200
    assert _verify(
        client, _register(client, email, vendor=True), "REGISTER", vendor=True,
    ).status_code == 200
    payload = {"identifier": email, "password": PASSWORD, "country_code": "NP"}
    customer = client.post(API + "/auth/login", json=payload).json()
    vendor = client.post(API + "/vendor/login", json=payload).json()
    customer_headers = {"Origin": settings.FRONTEND_URL, "X-CSRF-Token": customer["csrf_token"]}
    vendor_headers = {"Origin": settings.FRONTEND_URL, "X-CSRF-Token": vendor["csrf_token"]}
    assert client.post(API + "/vendor/token/refresh", headers=customer_headers).status_code == 403
    rotated = client.post(API + "/vendor/token/refresh", headers=vendor_headers)
    assert rotated.status_code == 200, rotated.text
    vendor_headers["X-CSRF-Token"] = rotated.json()["csrf_token"]
    assert client.post(API + "/vendor/logout", headers=vendor_headers).status_code == 200
    still_customer = client.post(API + "/auth/token/refresh", headers=customer_headers)
    assert still_customer.status_code == 200, still_customer.text


def test_legacy_seller_retains_application_and_staff_after_password_setup(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine,
) -> None:
    """Keep legacy seller ownership and staff grants without sharing credentials."""
    client, _ = client_and_clock
    email = "legacy-owner@example.com"
    buyer = client.get(API + "/me", headers=_login(client, email)).json()
    assert buyer["user_id"] == str(LEGACY_OWNER_ID)
    assert client.post(API + "/vendor/login", json={
        "identifier": email, "password": PASSWORD, "country_code": "NP",
    }).status_code == 401
    recovery = client.post(API + "/vendor/password/forgot", json={
        "email": email, "country_code": "NP", "locale_code": "en-NP",
    })
    assert recovery.status_code == 202
    grant = _verify(client, recovery.json(), "RESET", vendor=True).json()["grant"]
    new_password = make_test_password()
    assert client.post(API + "/vendor/password/reset", json={
        "grant": grant, "new_password": new_password, "locale_code": "en-NP",
    }).status_code == 200
    seller_headers = _login(client, email, new_password, vendor=True)
    seller = client.get(API + "/me", headers=seller_headers).json()
    assert seller["user_id"] != buyer["user_id"]
    assert client.get(
        f"{API}/vendor/applications/{LEGACY_APPLICATION_ID}", headers=seller_headers,
    ).status_code == 200
    with market_database.connect() as connection:
        membership = connection.execute(text("""
            SELECT member.user_id, account.portal, assignment.user_id, assignment.created_by
            FROM vendor.vendor_member AS member
            JOIN iam.user_account AS account ON account.user_id = member.user_id
            JOIN iam.user_role_assignment AS assignment USING (vendor_id)
            WHERE member.vendor_id = :vendor_id
        """), {"vendor_id": LEGACY_VENDOR_ID}).one()
    assert membership[0] != LEGACY_STAFF_ID
    assert membership[1:] == ("vendor", membership[0], LEGACY_OWNER_ID)


def test_company_application_enforces_private_country_policy(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine,
) -> None:
    """Require company evidence, persist it encrypted, and keep selling disabled."""
    client, _ = client_and_clock
    seller = "seller@example.com"
    assert _verify(
        client, _register(client, seller, vendor=True), "REGISTER", vendor=True,
    ).status_code == 200
    headers = _login(client, seller, vendor=True)
    draft = client.post(API + "/vendor/applications", headers=headers, json={
        "country_code": "NP", "legal_name": "Demo Trading", "display_name": "Demo",
        "vendor_type": "COMPANY",
    })
    assert draft.status_code == 201, draft.text
    application = draft.json()
    path = f"{API}/vendor/applications/{application['vendor_country_id']}"
    submit = {"terms_version": "dev-1", "policy_version": 1}
    rejected = client.post(path + "/submit", headers=headers, json=submit)
    assert rejected.status_code == 422
    assert rejected.json()["detail"]["code"] == "VENDOR_EVIDENCE_INCOMPLETE"
    business = client.put(path + "/business-details", headers=headers, json={
        "expected_version": application["version"], "business_registration_no": "DEMO-REG-1",
        "tax_registration_no": "DEMO-PAN-1", "vat_registration_no": "DEMO-VAT-1",
        "business_address": "Demo street, Kathmandu, Nepal",
    })
    assert business.status_code == 200, business.text
    assert business.headers["Cache-Control"] == "no-store"
    sample = b"synthetic seller evidence"
    for kind in ("REGISTRATION", "TAX", "OWNER_ID", "BANK"):
        payload = {"document_type": kind}
        if kind == "OWNER_ID":
            payload["owner_id_kind"] = "PASSPORT"
        upload = client.post(
            path + "/documents", headers=headers, data=payload,
            files={"file": ("sample.pdf", sample, "application/pdf")},
        )
        assert upload.status_code == 201, upload.text
        assert "storage_key" not in upload.json()
    content_path = f"{path}/documents/{upload.json()['vendor_document_id']}/content"
    recovered = client.get(content_path, headers=headers)
    assert recovered.content == sample
    assert recovered.headers["Cache-Control"] == "no-store"
    other = "outsider@example.com"
    assert _verify(client, _register(client, other, vendor=False), "REGISTER").status_code == 200
    outside = _login(client, other)
    assert client.get(content_path, headers=outside).status_code == 404
    assert client.post(
        path + "/documents", headers=outside, data={"document_type": "REGISTRATION"},
        files={"file": ("sample.pdf", sample, "application/pdf")},
    ).status_code == 404
    assert client.get(path + "/business-details", headers=outside).status_code == 404
    assert client.post(path + "/submit", headers=headers, json=submit | {"policy_version": 2}).status_code == 409
    accepted = client.post(path + "/submit", headers=headers, json=submit)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["onboarding_status"] == "SUBMITTED"
    assert accepted.json()["onboarding_policy_version"] == 1
    assert not accepted.json()["selling_enabled"]
    assert not accepted.json()["payout_enabled"]
    assert "DEMO-PAN-1" not in accepted.text
    with market_database.connect() as connection:
        stored = connection.execute(text("SELECT content, encrypted FROM vendor.private_document_file")).all()
        assert stored and all(row.encrypted and bytes(row.content) != sample for row in stored)


@pytest.mark.parametrize("vat_registered", [False, True])
def test_uae_seller_submission_checks_licence_and_conditional_vat(
    client_and_clock: tuple[TestClient, Clock], vat_registered: bool,
) -> None:
    """Require a current licence and the correct VAT evidence for each declaration."""
    client, clock = client_and_clock
    email = f"uae-{vat_registered}@example.com"
    assert _verify(
        client, _register(client, email, vendor=True), "REGISTER", vendor=True,
    ).status_code == 200
    headers = _login(client, email, vendor=True)
    draft = client.post(API + "/vendor/applications", headers=headers, json={
        "country_code": "AE", "legal_name": "  UAE Demo Trading  ", "display_name": "Demo",
        "vendor_type": "COMPANY",
    })
    assert draft.status_code == 201, draft.text
    assert draft.json()["legal_name"] == "UAE Demo Trading"
    path = f"{API}/vendor/applications/{draft.json()['vendor_country_id']}"
    submit = {"terms_version": "dev-1", "policy_version": 2}
    details = {
        "expected_version": draft.json()["version"], "business_registration_no": "DEMO-123",
        "business_address": "Demo office, Dubai, UAE", "licensing_jurisdiction": "FREE_ZONE",
        "licensing_authority": "Example Free Zone Authority",
    }
    initial = client.put(path + "/business-details", headers=headers, json=details)
    assert initial.status_code == 200, initial.text
    incomplete = client.post(path + "/submit", headers=headers, json=submit)
    assert "vat_registered" in incomplete.json()["detail"]["message"]
    details["expected_version"] = initial.json()["version"]
    invalid = client.put(path + "/business-details", headers=headers, json=details | {
        "vat_registered": vat_registered, "vat_registration_no": "not-a-TRN",
    })
    assert invalid.status_code == 422
    details["vat_registered"] = vat_registered
    if vat_registered:
        details["vat_registration_no"] = "100000000000001"
    saved = client.put(path + "/business-details", headers=headers, json=details)
    assert saved.status_code == 200, saved.text
    files = {"file": ("sample.pdf", b"Demo", "application/pdf")}
    expired = (clock.now - timedelta(days=1)).isoformat()
    valid_until = (clock.now + timedelta(days=45)).isoformat()
    for metadata in (
        {"document_type": "REGISTRATION", "expires_at": expired},
        {"document_type": "REGISTRATION"},
    ):
        response = client.post(path + "/documents", headers=headers, data=metadata, files=files)
        assert response.status_code == 422
    for metadata in (
        {"document_type": "REGISTRATION", "expires_at": valid_until},
        {"document_type": "OWNER_ID", "owner_id_kind": "EMIRATES_ID", "expires_at": valid_until},
        {"document_type": "BANK"},
    ):
        response = client.post(path + "/documents", headers=headers, data=metadata, files=files)
        assert response.status_code == 201, response.text
    if vat_registered:
        missing_certificate = client.post(path + "/submit", headers=headers, json=submit)
        assert missing_certificate.status_code == 422
        assert "TAX" in missing_certificate.json()["detail"]["message"]
        certificate = client.post(
            path + "/documents", headers=headers, data={"document_type": "TAX"}, files=files,
        )
        assert certificate.status_code == 201, certificate.text
    result = client.post(path + "/submit", headers=headers, json=submit)
    assert result.status_code == 200, result.text
    assert result.json()["onboarding_status"] == "SUBMITTED"
    assert not result.json()["selling_enabled"]
