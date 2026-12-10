"""Verify signup and seller country onboarding against a migrated database."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.orm import Session, SessionTransaction

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.database import get_db
from app.modules.access.bootstrap import configure_access
from app.modules.admin.onboarding_policy import AdminEvidenceChecklist, load_country_admin_policy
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
    assert {
        row["code"]: [
            (language["language_code"], language["locale_code"], language["direction"])
            for language in row["languages"]
        ]
        for row in response.json()
    } == {
        "NP": [("en", "en-NP", "LTR"), ("ne", "ne-NP", "LTR")],
        "AE": [("en", "en-AE", "LTR"), ("ar", "ar-AE", "RTL")],
        "VN": [("en", "en-VN", "LTR"), ("vi", "vi-VN", "LTR")],
        "KH": [("en", "en-KH", "LTR"), ("km", "km-KH", "LTR")],
    }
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


def test_development_migration_seeds_country_admin_checklists(market_database: Engine) -> None:
    """Make every supported market ready for invitations on a fresh development database."""
    path = Path(__file__).resolve().parents[3] / "docs" / "backend" / "country-admin-policy-drafts.json"
    expected = json.loads(path.read_text(encoding="utf-8"))
    assert set(expected) == {"NP", "AE", "VN", "KH"}
    with Session(market_database) as db:
        for country_code, checklist in expected.items():
            active = load_country_admin_policy(DatabaseCountryReader(db), country_code)
            assert active.version == 1
            assert active.checklist == AdminEvidenceChecklist.model_validate(checklist)


@pytest.mark.parametrize("alternatives", [False, True])
def test_admin_onboarding_requires_an_active_policy_and_super_admin(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine, alternatives: bool,
) -> None:
    """Keep staff checklists private and fail closed for inactive policies."""
    client, _ = client_and_clock
    email = f"admin-checklist-{alternatives}@example.com"
    signup = _register(client, email, vendor=False)
    assert _verify(client, signup, "REGISTER").status_code == 200
    headers = _login(client, email)
    country_code = "VN" if alternatives else "NP"
    url = f"{API}/admin/country-admin-onboarding/requirements/{country_code}"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=headers).status_code == 403
    user_id = client.get(f"{API}/me", headers=headers).json()["user_id"]
    payload = '{"documents":[{"code":"IDENTITY","label":"Approved identity evidence"}]}'
    if alternatives:
        payload = (
            '{"one_of":[{"code":"IDENTITY","label":"Identity document","options":['
            '{"code":"VN_IDENTITY_CARD","label":"Vietnamese identity card"},'
            '{"code":"VN_PASSPORT","label":"Vietnamese passport"}]}]}'
        )
    with market_database.begin() as connection:
        connection.execute(text("""
            INSERT INTO iam.user_role_assignment (assignment_id, user_id, role_id, scope_type, created_by)
            SELECT gen_random_uuid(), :user_id, role_id, 'GLOBAL', :user_id
            FROM iam.role WHERE code = 'SUPER_ADMIN'
        """), {"user_id": user_id})
        connection.execute(text("""
            INSERT INTO market.country_policy (
                country_id, policy_type, version, payload, effective_from, status, created_by
            )
            SELECT country_id, 'COUNTRY_ADMIN_ONBOARDING', 2, CAST(:payload AS jsonb),
                now() - interval '1 minute', 'APPROVED', :user_id
            FROM market.country WHERE code = :country_code
        """), {
            "country_code": country_code,
            "payload": payload,
            "user_id": user_id,
        })
    before_activation = client.get(url, headers=headers)
    assert before_activation.status_code == 200
    assert before_activation.json()["version"] == 1
    with market_database.begin() as connection:
        connection.execute(text("""
            UPDATE market.country_policy SET status = 'ACTIVE', effective_from = now()
            WHERE policy_type = 'COUNTRY_ADMIN_ONBOARDING' AND created_by = :user_id
        """), {"user_id": user_id})
    response = client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["country_code"] == country_code
    assert response.json()["version"] == 2
    checklist = response.json()["checklist"]
    if alternatives:
        assert checklist["documents"] == []
        assert [option["code"] for option in checklist["one_of"][0]["options"]] == [
            "VN_IDENTITY_CARD", "VN_PASSPORT",
        ]
    else:
        assert checklist["documents"] == [
            {"code": "IDENTITY", "label": "Approved identity evidence", "document_number_required": False},
        ]
        assert checklist["one_of"] == []
    with market_database.begin() as connection:
        connection.execute(text("""
            UPDATE market.country_policy SET status = 'RETIRED'
            WHERE policy_type = 'COUNTRY_ADMIN_ONBOARDING' AND created_by = :user_id
        """), {"user_id": user_id})


def test_super_admin_country_list_resolves_persisted_markets(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine,
) -> None:
    """Resolve dashboard market codes using the request's database session."""
    client, _ = client_and_clock
    headers = _onboarding_super_admin(client, market_database, email="markets-super-admin@example.com")
    response = client.get(f"{API}/admin/countries", headers=headers)
    assert response.status_code == 200, response.text
    nepal = next(country for country in response.json() if country["code"] == "NP")
    assert nepal["applications"] >= 1


def test_country_admin_dashboard_cannot_read_other_markets_or_global_data(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine,
) -> None:
    """Enforce the assigned market before returning dashboard data."""
    client, _ = client_and_clock
    email = "country-dashboard-test@example.com"
    signup = _register(client, email, vendor=False)
    assert _verify(client, signup, "REGISTER").status_code == 200
    headers = _login(client, email)
    user_id = client.get(f"{API}/me", headers=headers).json()["user_id"]
    _assign_nepal_admin(market_database, user_id)
    def runtime_db() -> Iterator[Session]:
        """Check country dashboards and catalog routes under the runtime role."""
        yield from _runtime_sessions(market_database)
    client.app.dependency_overrides[get_db] = runtime_db
    nepal = client.get(f"{API}/admin/countries/NP/overview", headers=headers)
    assert nepal.status_code == 200, nepal.text
    assert nepal.json()["code"] == "NP"
    assert nepal.json()["applications"] >= 1
    assert client.get(f"{API}/admin/countries/AE/overview", headers=headers).status_code == 403
    assert client.get(f"{API}/admin/overview", headers=headers).status_code == 403
    assert client.get(f"{API}/admin/customers", headers=headers).status_code == 403
    for path in ("vendors", "vendor-applications", "catalog/products", "catalog/offers", "catalog/categories",
                 "catalog/brands", f"vendors/{LEGACY_VENDOR_ID}"):
        url = f"{API}/admin/{path}"
        assert client.get(url, headers=headers).status_code == 403
        assert client.get(url, params={"country_code": "AE"}, headers=headers).status_code == 403
        response = client.get(url, params={"country_code": "NP"}, headers=headers)
        assert response.status_code == 200, response.text
        if path == "vendors":
            assert response.headers["Cache-Control"] == "no-store"
            seller = next(item for item in response.json()["items"] if item["vendor_id"] == str(LEGACY_VENDOR_ID))
            assert seller["owner_email"] == "legacy-owner@example.com"
            assert seller["owner_email_masked"] != seller["owner_email"]
        if path == f"vendors/{LEGACY_VENDOR_ID}":
            assert "owner_email" not in response.json()
    _exercise_country_catalog_review(client, market_database, headers, user_id)


def _exercise_country_catalog_review(
    client: TestClient, database: Engine, reviewer: dict[str, str], user_id: str,
) -> None:
    """Moderate the Nepal submission of a product without changing UAE moderation."""
    identifiers = {"product": uuid4(), "brand": uuid4(), "category": uuid4(), "owner": user_id}
    with database.begin() as connection:
        connection.execute(text("""
            INSERT INTO catalog.category (category_id, code) VALUES (:category, 'market-admin-test')
        """), identifiers)
        connection.execute(text("""
            INSERT INTO catalog.brand (brand_id, name) VALUES (:brand, 'Market Admin Test')
        """), identifiers)
        connection.execute(text("""
            INSERT INTO catalog.product (product_id, brand_id, category_id, created_by)
            VALUES (:product, :brand, :category, :owner)
        """), identifiers)
        connection.execute(text("""
            INSERT INTO catalog.product_country (product_id, country_id)
            SELECT :product, country_id FROM market.country WHERE code IN ('NP', 'AE')
        """), identifiers)
    query = client.get(f"{API}/admin/catalog/products", params={"country_code": "NP"}, headers=reviewer)
    assert query.status_code == 200, query.text
    product = next(item for item in query.json()["items"] if item["product_id"] == str(identifiers["product"]))
    assert [country["country_code"] for country in product["countries"]] == ["NP"]
    elevated = {**reviewer, "X-Step-Up-Grant": _approval_grant(client, reviewer, "catalog.product.moderate")}
    url = f"{API}/catalog/products/{identifiers['product']}/moderate"
    assert client.post(url, json={"country_code": "AE", "decision": "APPROVED"}, headers=elevated).status_code == 403
    approved = client.post(url, json={"country_code": "NP", "decision": "APPROVED"}, headers=elevated)
    assert approved.status_code == 200, approved.text
    with database.connect() as connection:
        rows = connection.execute(text("""
            SELECT code, moderation_status FROM catalog.product_country
            JOIN market.country USING (country_id) WHERE product_id = :product
        """), identifiers)
        assert {code: status for code, status in rows} == {"NP": "APPROVED", "AE": "PENDING"}
    _exercise_country_offer_publication(client, database, reviewer, identifiers)


def _exercise_country_offer_publication(
    client: TestClient, database: Engine, reviewer: dict[str, str], product: dict[str, UUID | str],
) -> None:
    """Publish an eligible offer without vendor membership or foreign-market access."""
    identifiers = {**product, **{key: uuid4() for key in ("vendor", "store", "sku", "offer")}}
    with database.begin() as connection:
        identifiers["country"] = connection.scalar(text("SELECT country_id FROM market.country WHERE code = 'NP'"))
        connection.execute(text("""
            INSERT INTO vendor.vendor
                (vendor_id, legal_name, display_name, vendor_type, registration_country_id, created_by_user_id)
            VALUES (:vendor, 'Catalog Test', 'Catalog Test', 'COMPANY', :country, :owner)
        """), identifiers)
        connection.execute(text("""
            INSERT INTO vendor.vendor_country
                (vendor_country_id, vendor_id, country_id, onboarding_status, selling_enabled, approved_at, approved_by)
            VALUES (gen_random_uuid(), :vendor, :country, 'APPROVED', true, now(), :owner)
        """), identifiers)
        connection.execute(text("""
            INSERT INTO vendor.store (store_id, vendor_id, country_id, slug)
            VALUES (:store, :vendor, :country, 'catalog-test')
        """), identifiers)
        connection.execute(text("""
            INSERT INTO catalog.category_country (category_id, country_id, enabled)
            VALUES (:category, :country, true)
        """), identifiers)
        connection.execute(text("""
            INSERT INTO catalog.sku (sku_id, product_id, sku_code) VALUES (:sku, :product, 'TEST')
        """), identifiers)
        connection.execute(text("""
            INSERT INTO catalog.seller_offer (offer_id, vendor_id, store_id, sku_id, seller_sku)
            VALUES (:offer, :vendor, :store, :sku, 'TEST')
        """), identifiers)
        connection.execute(text("""
            INSERT INTO catalog.offer_country (offer_id, country_id, currency_code, list_price)
            VALUES (:offer, :country, 'NPR', 500)
        """), identifiers)
    elevated = {**reviewer, "X-Step-Up-Grant": _approval_grant(client, reviewer, "catalog.offer.publish")}
    url = f"{API}/catalog/offers/{identifiers['offer']}/publish"
    assert client.post(url, json={"country_code": "AE"}, headers=elevated).status_code in (403, 404)
    published = client.post(url, json={"country_code": "NP"}, headers=elevated)
    assert published.status_code == 200, published.text
    assert published.json()["publication_status"] == "PUBLISHED"


def _assign_nepal_admin(market_database: Engine, user_id: str) -> None:
    """Assign the existing Country Admin role to a test account in Nepal."""
    with market_database.begin() as connection:
        connection.execute(text("""
            INSERT INTO iam.user_role_assignment (
                assignment_id, user_id, role_id, scope_type, scope_id, country_id, created_by
            )
            SELECT gen_random_uuid(), :user_id, role.role_id, 'COUNTRY',
                country.country_id, country.country_id, :user_id
            FROM iam.role AS role CROSS JOIN market.country AS country
            WHERE role.code = 'COUNTRY_ADMIN' AND country.code = 'NP'
        """), {"user_id": user_id})


def test_country_admin_invitation_review_and_scoped_login(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep nominee sessions isolated until one submitted revision is approved."""
    client, clock = client_and_clock
    app = client.app
    assert isinstance(app, FastAPI)
    def runtime_db() -> Iterator[Session]:
        """Supply the PostgreSQL runtime role through FastAPI's session dependency."""
        yield from _runtime_sessions(market_database)
    app.dependency_overrides[get_db] = runtime_db
    monkeypatch.setattr(settings, "COUNTRY_ADMIN_DOCUMENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    admin = _onboarding_super_admin(client, market_database)
    prefix = f"{API}/admin/country-admin-onboarding"
    email = "country-admin-nominee@example.com"
    payload = {
        "first_name": "Asha", "last_name": "Sharma", "email": email,
        "phone_e164": "+9779801234567", "country_code": "NP",
    }
    invite = client.post(f"{prefix}/applications", headers=admin, json=payload)
    assert invite.status_code == 201, invite.text
    assert "invitation_token" not in invite.json()
    app_id = invite.json()["application_id"]
    path = f"{prefix}/applications/{app_id}"
    old_link = _staff_setup_link(tmp_path)
    assert client.post(f"{path}/resend-invitation", headers=admin).status_code == 429
    clock.advance(61)
    assert client.post(f"{path}/resend-invitation", headers=admin).status_code == 200
    assert client.post(f"{prefix}/nominee/accept", json=old_link).status_code == 401
    setup = _staff_setup_link(tmp_path)
    accepted = client.post(f"{prefix}/nominee/accept", json=setup)
    assert accepted.status_code == 200, accepted.text
    assert client.post(f"{prefix}/nominee/accept", json=setup).status_code == 401
    nominee = {"Authorization": f"Bearer {accepted.json()['onboarding_token']}"}
    staff_login = {"identifier": email, "password": PASSWORD, "country_code": "NP"}
    pending = client.post(f"{API}/admin/country-admin/login", json=staff_login)
    assert pending.status_code == 200, pending.text
    assert pending.json()["session_type"] == "onboarding"
    assert pending.json()["application_status"] == "DRAFT"
    assert "access_token" not in pending.json()
    assert "set-cookie" not in pending.headers
    assert client.get(f"{prefix}/nominee/me", headers=nominee).status_code == 401
    nominee = {"Authorization": f"Bearer {pending.json()['onboarding_token']}"}
    assert client.get(f"{API}/admin/countries/NP/overview", headers=nominee).status_code == 401
    assert client.post(f"{API}/admin/country-admin/login", json={**staff_login, "country_code": "AE"}).status_code == 401
    assert client.post(f"{API}/auth/login", json=staff_login).status_code == 401
    assert client.get(f"{prefix}/applications", headers=nominee).status_code == 401
    assert client.post(f"{prefix}/nominee/submit", headers=nominee).status_code == 409
    first = _submit_staff_evidence(client, f"{prefix}/nominee", nominee, b"%PDF-1.7\nsynthetic first test document")
    document_url = f"{path}/documents/{first}"
    assert client.get(document_url, headers=nominee).status_code == 401
    assert client.get(document_url, headers=admin).content == b"%PDF-1.7\nsynthetic first test document"
    held = client.post(f"{path}/decision", headers=admin, json={
        "submission_revision": 1, "decision": "CORRECTIONS_REQUIRED", "reason": "Upload a readable copy.",
    })
    assert held.status_code == 200, held.text
    assert client.get(f"{prefix}/nominee/me", headers=nominee).json()["decisions"][0]["reason"] == (
        "Upload a readable copy."
    )
    assert client.post(f"{prefix}/nominee/submit", headers=nominee).status_code == 409
    _submit_staff_evidence(client, f"{prefix}/nominee", nominee, b"%PDF-1.7\nsynthetic replacement")
    previous = {"submission_revision": 1, "decision": "APPROVED"}
    assert client.post(f"{path}/decision", headers=admin, json=previous).status_code == 409
    approval = {**previous, "submission_revision": 2}
    assert client.post(f"{path}/decision", headers=admin, json=approval).status_code == 422
    bad_grant = {**admin, "X-Step-Up-Grant": "invalid-grant"}
    assert client.post(f"{path}/decision", headers=bad_grant, json=approval).status_code == 403
    pending = client.post(f"{API}/admin/country-admin/login", json=staff_login)
    assert pending.status_code == 200
    assert pending.json()["session_type"] == "onboarding"
    assert pending.json()["application_status"] == "SUBMITTED"
    nominee = {"Authorization": f"Bearer {pending.json()['onboarding_token']}"}
    elevated = {**admin, "X-Step-Up-Grant": _approval_grant(client, admin)}
    approved = client.post(f"{path}/decision", headers=elevated, json=approval)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"
    assert len(approved.json()["decisions"]) == 2
    assert client.post(f"{path}/decision", headers=elevated, json=approval).status_code == 409
    assert client.get(f"{prefix}/nominee/me", headers=nominee).status_code == 401
    assert client.post(f"{API}/admin/country-admin/login", json={**staff_login, "country_code": "AE"}).status_code == 401
    logged_in = client.post(f"{API}/admin/country-admin/login", json=staff_login)
    assert logged_in.status_code == 200, logged_in.text
    assert logged_in.json()["session_type"] == "admin"
    assert "onboarding_token" not in logged_in.json()
    staff = {"Authorization": f"Bearer {logged_in.json()['access_token']}"}
    assert client.get(f"{API}/admin/countries/NP/overview", headers=staff).status_code == 200
    assert client.get(f"{API}/admin/countries/AE/overview", headers=staff).status_code == 403
    assert client.get(f"{prefix}/applications", headers=staff).status_code == 403
    operations = _exercise_country_staff_onboarding(client, staff, admin, tmp_path)
    _exercise_country_staff_seller_reviews(client, operations)
    _exercise_staff_session(client, logged_in.json()["csrf_token"])
    with market_database.connect() as connection:
        blob = connection.scalar(
            text("SELECT ciphertext FROM iam.country_admin_evidence WHERE document_id = :id"), {"id": first},
        )
    assert blob and b"synthetic first test document" not in bytes(blob)


def _exercise_country_staff_seller_reviews(client: TestClient, operations: dict[str, str]) -> None:
    """Allow seller reviews only within the assigned market under the runtime role."""
    reviews = f"{API}/vendor/reviews"
    assert client.get(reviews, params={"country_code": "AE"}, headers=operations).status_code == 403
    available = client.get(reviews, params={"country_code": "NP"}, headers=operations)
    assert available.status_code == 200, available.text


def test_rejected_nominee_can_resubmit_or_receive_a_new_invitation(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Require corrected evidence and invalidate the old session on reinvitation."""
    client, _ = client_and_clock
    monkeypatch.setattr(settings, "COUNTRY_ADMIN_DOCUMENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    admin = _onboarding_super_admin(client, market_database, email="rejecting-super-admin@example.com")
    prefix = f"{API}/admin/country-admin-onboarding"
    email = "rejected-nominee@example.com"
    contact = {
        "first_name": "Asha", "last_name": "Sharma", "email": email,
        "phone_e164": "+9779801234568", "country_code": "NP",
    }
    initial = client.post(f"{prefix}/applications", headers=admin, json=contact)
    assert initial.status_code == 201, initial.text
    accepted = client.post(f"{prefix}/nominee/accept", json=_staff_setup_link(tmp_path))
    assert accepted.status_code == 200, accepted.text
    old = {"Authorization": f"Bearer {accepted.json()['onboarding_token']}"}
    login_url = f"{API}/admin/country-admin/login"
    login = {"identifier": email, "password": PASSWORD, "country_code": "NP"}
    resumed = client.post(login_url, json=login)
    assert resumed.status_code == 200, resumed.text
    assert client.get(f"{prefix}/nominee/me", headers=old).status_code == 401
    nominee = {"Authorization": f"Bearer {resumed.json()['onboarding_token']}"}
    app_id = initial.json()["application_id"]
    _submit_staff_evidence(client, f"{prefix}/nominee", nominee, b"%PDF-1.7\nsynthetic rejected document")
    review = client.post(f"{prefix}/applications/{app_id}/decision", headers=admin, json={
        "decision": "REJECTED", "submission_revision": 1, "reason": "Identity could not be verified.",
    })
    assert review.status_code == 200, review.text
    resumed = client.post(login_url, json=login)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["session_type"] == "onboarding"
    assert resumed.json()["application_status"] == "REJECTED"
    nominee = {"Authorization": f"Bearer {resumed.json()['onboarding_token']}"}
    rejected = client.get(f"{prefix}/nominee/me", headers=nominee).json()
    assert rejected["status"] == "REJECTED"
    assert rejected["decisions"][0]["reason"] == "Identity could not be verified."
    assert client.post(f"{prefix}/nominee/submit", headers=nominee).status_code == 409
    _submit_staff_evidence(client, f"{prefix}/nominee", nominee, b"%PDF-1.7\ncorrected evidence after rejection")
    assert client.get(f"{prefix}/nominee/me", headers=nominee).json()["submission_revision"] == 2
    second_review = client.post(f"{prefix}/applications/{app_id}/decision", headers=admin, json={
        "decision": "REJECTED", "submission_revision": 2, "reason": "Identity is still unreadable.",
    })
    assert second_review.status_code == 200, second_review.text
    new_invite = client.post(f"{prefix}/applications", headers=admin, json=contact)
    assert new_invite.status_code == 201, new_invite.text
    assert new_invite.json()["application_id"] != app_id
    assert client.get(f"{prefix}/nominee/me", headers=nominee).status_code == 401
    assert client.post(login_url, json=login).status_code == 401


def _exercise_country_staff_onboarding(
    client: TestClient, manager: dict[str, str], super_admin: dict[str, str], outbox: Path,
) -> dict[str, str]:
    """Keep delegated Country Operations onboarding scoped and isolated."""
    email = "country-operations@example.com"
    admin = f"{API}/admin"
    nominee_url = f"{admin}/country-team/onboarding"
    review_url = f"{admin}/countries/NP/staff/applications"
    contact = {"first_name": "Asha", "last_name": "Test", "email": email, "phone_e164": "+9779801234561"}
    assert client.post(review_url.replace("/NP/", "/AE/"), json=contact, headers=manager).status_code == 403
    assert client.post(review_url, json={**contact, "role_code": "COUNTRY_ADMIN"}, headers=manager).status_code == 422
    invited = client.post(review_url, json={**contact, "role_code": "COUNTRY_CATALOG_MODERATOR"}, headers=manager)
    assert invited.status_code == 201, invited.text
    row = invited.json()
    assert row["role_code"] == "COUNTRY_CATALOG_MODERATOR"
    path = f"{review_url}/{row['application_id']}"
    assert client.get(f"{admin}/country-admin-onboarding/applications/{row['application_id']}",
                      headers=super_admin).status_code == 404
    assert client.get(review_url, headers=manager).json()[0]["application_id"] == row["application_id"]
    accepted = client.post(f"{nominee_url}/accept", json=_staff_setup_link(outbox))
    assert accepted.status_code == 200, accepted.text
    login_url = f"{admin}/country-team/login"
    credentials = {"identifier": email, "password": PASSWORD, "country_code": "NP"}
    pending = client.post(login_url, json=credentials)
    assert pending.status_code == 200, pending.text
    nominee = {"Authorization": f"Bearer {pending.json()['onboarding_token']}"}
    assert client.get(f"{admin}/country-staff/onboarding/me", headers=nominee).status_code == 200
    document = _submit_staff_evidence(client, nominee_url, nominee, b"%PDF-1.7\nstaff")
    assert client.get(f"{path}/documents/{document}", headers=manager).content == b"%PDF-1.7\nstaff"
    approval = {"decision": "APPROVED", "submission_revision": 1}
    assert client.post(f"{path}/decision", json=approval, headers=manager).status_code == 422
    corrections = client.post(f"{path}/decision", headers=manager, json={
        "decision": "CORRECTIONS_REQUIRED", "submission_revision": 1, "reason": "Upload a readable copy.",
    })
    assert corrections.status_code == 200, corrections.text
    assert client.get(f"{nominee_url}/me", headers=nominee).json()["status"] == "CORRECTIONS_REQUIRED"
    _submit_staff_evidence(client, nominee_url, nominee, b"%PDF-1.7\ncorrected staff")
    approval["submission_revision"] = 2
    elevated = {**manager, "X-Step-Up-Grant": _approval_grant(client, manager)}
    approved = client.post(f"{path}/decision", json=approval, headers=elevated)
    assert approved.status_code == 200, approved.text
    assert client.get(f"{nominee_url}/me", headers=nominee).status_code == 401
    assert client.post(login_url, json={**credentials, "country_code": "AE"}).status_code == 401
    change = {"role_code": "COUNTRY_OPERATIONS", "reason": "Move the employee to seller review."}
    grant = {**manager, "X-Step-Up-Grant": _approval_grant(client, manager)}
    changed = client.patch(f"{path}/role", json=change, headers=grant)
    assert changed.status_code == 200, changed.text
    assert changed.json()["role_code"] == "COUNTRY_OPERATIONS"
    with TestClient(client.app, base_url="https://testserver", client=("198.51.100.40", 50000)) as staff_client:
        signed_in = staff_client.post(login_url, json=credentials)
        assert signed_in.status_code == 200, signed_in.text
        assert signed_in.json()["role_code"] == "COUNTRY_OPERATIONS"
        operations = {"Authorization": f"Bearer {signed_in.json()['access_token']}"}
        assert staff_client.get(review_url, headers=operations).status_code == 403
        assert staff_client.get(f"{admin}/countries/NP/overview", headers=operations).status_code == 403
        assert staff_client.get(f"{API}/access/me", headers=operations).json()["roles"] == ["COUNTRY_OPERATIONS"]
        refresh_headers = {"Origin": settings.FRONTEND_URL, "X-CSRF-Token": signed_in.json()["csrf_token"]}
        refreshed = staff_client.post(f"{admin}/country-admin/token/refresh", headers=refresh_headers)
        assert refreshed.status_code == 200, refreshed.text
        refresh_headers["X-CSRF-Token"] = refreshed.json()["csrf_token"]
        refreshed = staff_client.post(f"{admin}/country-staff/token/refresh", headers=refresh_headers)
        assert refreshed.status_code == 200, refreshed.text
        refresh_headers["X-CSRF-Token"] = refreshed.json()["csrf_token"]
        refreshed = staff_client.post(f"{admin}/country-team/token/refresh", headers=refresh_headers)
        assert refreshed.status_code == 200, refreshed.text
        return {"Authorization": f"Bearer {refreshed.json()['access_token']}"}


def _exercise_staff_session(client: TestClient, csrf: str) -> None:
    """Rotate and revoke the staff cookie without relying on customer cookies."""
    path = f"{API}/admin/country-team"
    headers = {"Origin": settings.FRONTEND_URL, "X-CSRF-Token": csrf}
    refreshed = client.post(f"{path}/token/refresh", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    credentials = refreshed.json()
    headers["X-CSRF-Token"] = credentials["csrf_token"]
    assert client.post(f"{path}/logout", headers=headers).status_code == 200
    bearer = {"Authorization": f"Bearer {credentials['access_token']}"}
    assert client.get(f"{API}/access/me", headers=bearer).status_code == 401


def _runtime_sessions(database: Engine) -> Iterator[Session]:
    """Run the actual onboarding endpoints under the deployment database role."""
    with Session(database) as db:
        event.listen(db, "after_begin", _bind_runtime_role)
        yield db


def _bind_runtime_role(db: Session, transaction: SessionTransaction, connection: Connection) -> None:
    """Use the unprivileged runtime role for each request transaction."""
    del db, transaction
    connection.exec_driver_sql("SET LOCAL ROLE sukilo_runtime")


def _onboarding_super_admin(
    client: TestClient, database: Engine, *, email: str = "onboarding-super-admin@example.com",
) -> dict[str, str]:
    """Prepare a global administrator who can use the migrated checklists."""
    assert _verify(client, _register(client, email, vendor=False), "REGISTER").status_code == 200
    credentials = {"identifier": email, "password": PASSWORD}
    path = f"{API}/admin/super-admin/login"
    assert client.post(path, json=credentials).status_code == 401
    with database.begin() as connection:
        actor_id = connection.scalar(text("SELECT user_id FROM iam.user_account WHERE email = :email"), {"email": email})
        connection.execute(text("""
            INSERT INTO iam.user_role_assignment (assignment_id, user_id, role_id, scope_type, created_by)
            SELECT gen_random_uuid(), :user_id, role_id, 'GLOBAL', :user_id
            FROM iam.role WHERE code = 'SUPER_ADMIN'
        """), {"user_id": actor_id})
    response = client.post(path, json=credentials)
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _staff_setup_link(outbox: Path) -> dict[str, str]:
    """Extract the newest one-time setup link from the private test outbox."""
    message = BytesParser(policy=policy.default).parsebytes(
        sorted(outbox.glob("*-staff-invitation.eml"))[-1].read_bytes(),
    )
    link = str(message.get_payload(decode=True).decode()).splitlines()[0].removeprefix("Set your password: ")
    params = parse_qs(urlsplit(link).fragment)
    return {"application_id": params["application_id"][0], "invitation_token": params["invitation_token"][0],
            "new_password": PASSWORD}


def _submit_staff_evidence(client: TestClient, applicant_url: str, headers: dict[str, str], content: bytes) -> str:
    """Upload a supported private file and freeze the current revision."""
    uploaded = client.post(
        f"{applicant_url}/documents", headers=headers, data={"document_code": "NP_NATIONAL_ID"},
        files={"file": ("sample.pdf", content, "application/pdf")},
    )
    assert uploaded.status_code == 201, uploaded.text
    submitted = client.post(f"{applicant_url}/submit", headers=headers)
    assert submitted.status_code == 200, submitted.text
    return uploaded.json()["document_id"]


def _approval_grant(
    client: TestClient, headers: dict[str, str], action: str = "iam.assignment.grant",
) -> str:
    """Exchange an administrator's OTP for a scoped approval grant."""
    response = client.post(f"{API}/auth/step-up/request", headers=headers, json={
        "password": PASSWORD, "locale_code": "en-NP", "action_class": action,
    })
    assert response.status_code == 202, response.text
    challenge = response.json()
    verified = client.post(f"{API}/auth/otp/verify", headers=headers, json={
        "challenge_id": challenge["challenge_id"], "code": challenge["dev_code"],
        "purpose": "STEP_UP", "action_class": action,
    })
    assert verified.status_code == 200, verified.text
    return verified.json()["grant"]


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


def test_portal_session_management_is_account_owned(
    client_and_clock: tuple[TestClient, Clock], market_database: Engine,
) -> None:
    """List and revoke only the caller's sessions using the correct portal."""
    client, _ = client_and_clock
    admin = _onboarding_super_admin(client, market_database, email="session-admin@example.com")
    email = "session-vendor@example.com"
    assert _verify(client, _register(client, email, vendor=True), "REGISTER", vendor=True).status_code == 200
    seller = _login(client, email, vendor=True)
    second_seller = _login(client, email, vendor=True)
    vendor_sessions = f"{API}/vendor/sessions"
    super_sessions = f"{API}/admin/super-admin/sessions"
    admin_id = client.get(super_sessions, headers=admin).json()[0]["session_id"]
    assert client.get(super_sessions, headers=seller).status_code == 403
    assert client.get(vendor_sessions, headers=admin).status_code == 403
    assert client.delete(f"{vendor_sessions}/{admin_id}", headers=seller).status_code == 404
    entries = client.get(vendor_sessions, headers=seller).json()
    assert len(entries) == 2
    other_id = next(entry["session_id"] for entry in entries if not entry["is_current"])
    assert client.delete(f"{vendor_sessions}/{other_id}", headers=seller).status_code == 200
    assert client.get(vendor_sessions, headers=second_seller).status_code == 401
    assert client.post(f"{vendor_sessions}/revoke-all", headers=seller, json={}).status_code == 200
    assert client.get(vendor_sessions, headers=seller).status_code == 401
    assert client.post(f"{super_sessions}/revoke-all", headers=admin, json={}).status_code == 200
    assert client.get(super_sessions, headers=admin).status_code == 401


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
    _exercise_seller_rejection_and_resubmission(client, market_database, headers, application["vendor_country_id"])
    _exercise_vendor_staff_review(client, seller, application["vendor_id"])


def _exercise_vendor_staff_review(client: TestClient, email: str, vendor_id: str) -> None:
    """Keep staff approval and optional evidence limited to one vendor and country."""
    owner = _login(client, email, vendor=True)
    nominee_email = "vendor-staff-review@example.com"
    assert _verify(client, _register(client, nominee_email, vendor=True), "REGISTER", vendor=True).status_code == 200
    nominee = _login(client, nominee_email, vendor=True)
    root = f"{API}/vendor/team"
    invite = {
        "vendor_id": vendor_id, "country_code": "NP", "email": nominee_email,
        "role_code": "VENDOR_CATALOG_STAFF",
    }
    created = client.post(f"{root}/invitations", headers=owner, json=invite)
    assert created.status_code == 201, created.text
    body = created.json()
    url = f"{root}/applications/{body['invitation_id']}"
    applicant_url = f"{root}/onboarding/{body['invitation_id']}"
    accepted = client.post(
        f"{applicant_url}/accept", headers=nominee, json={"token": body["token"]},
    )
    assert accepted.status_code == 204, accepted.text
    assert client.get(f"{API}/access/me", headers=nominee).json()["roles"] == []
    assert client.get(applicant_url, headers=nominee).json()["review_status"] == "DRAFT"
    assert client.post(f"{applicant_url}/submit", headers=nominee).json()["has_evidence"] is False
    approval = {"decision": "APPROVED", "submission_revision": 1}
    assert client.post(f"{url}/decision", headers=nominee, json=approval).status_code == 403
    correction = {
        "decision": "CORRECTIONS_REQUIRED", "submission_revision": 1,
        "reason": "Add the employment letter if available.",
    }
    assert client.post(f"{url}/decision", headers=owner, json=correction).status_code == 200
    proof = b"%PDF-1.7\nsynthetic employment letter"
    upload = client.put(
        f"{applicant_url}/evidence", headers=nominee, files={"file": ("letter.pdf", proof, "application/pdf")},
    )
    assert upload.status_code == 200, upload.text
    assert client.get(f"{applicant_url}/evidence", headers=nominee).content == proof
    assert client.post(f"{applicant_url}/submit", headers=nominee).status_code == 200
    assert client.get(f"{url}/evidence", headers=owner).content == proof
    assert client.post(f"{url}/decision", headers=owner, json=approval).status_code == 409
    approved = client.post(f"{url}/decision", headers=owner, json={**approval, "submission_revision": 2})
    assert approved.status_code == 200, approved.text
    assert client.get(f"{API}/access/me", headers=nominee).status_code == 401
    changed = client.patch(f"{url}/role", headers=owner, json={
        "role_code": "VENDOR_FULFILLMENT_STAFF", "reason": "Moved to warehouse operations.",
    })
    assert changed.status_code == 200, changed.text
    nominee = _login(client, nominee_email, vendor=True)
    assert client.get(f"{API}/access/me", headers=nominee).json()["roles"] == ["VENDOR_FULFILLMENT_STAFF"]
    removed = client.post(f"{url}/revoke", headers=owner, json={"reason": "Staff appointment ended."})
    assert removed.status_code == 204, removed.text
    nominee = _login(client, nominee_email, vendor=True)
    assert client.get(f"{API}/access/me", headers=nominee).json()["roles"] == []
    _approve_vendor_staff_without_proof(client, f"{API}/vendor/staff", owner, nominee, invite)


def _approve_vendor_staff_without_proof(
    client: TestClient, root: str, owner: dict[str, str], nominee: dict[str, str], invite: dict[str, str],
) -> None:
    """Approve an invitation without requiring proof, including after a prior revocation."""
    created = client.post(f"{root}/invitations", headers=owner, json=invite)
    assert created.status_code == 201, created.text
    row = created.json()
    invitation_id = row["invitation_id"]
    accepted = client.post(
        f"{root}/invitations/{invitation_id}/accept", headers=nominee, json={"token": row["token"]},
    )
    assert accepted.status_code == 204, accepted.text
    url = f"{root}/applications/{invitation_id}"
    assert client.post(f"{url}/submit", headers=nominee).status_code == 200
    approved = client.post(
        f"{url}/decision", headers=owner, json={"decision": "APPROVED", "submission_revision": 1},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["has_evidence"] is False


def _exercise_seller_rejection_and_resubmission(
    client: TestClient, database: Engine, seller: dict[str, str], application_id: str,
) -> None:
    """Confirm a Country Admin can reject, then approve a corrected application at runtime."""
    email = "seller-review-admin@example.com"
    assert _verify(client, _register(client, email, vendor=False), "REGISTER").status_code == 200
    reviewer = _login(client, email)
    _assign_nepal_admin(database, client.get(f"{API}/me", headers=reviewer).json()["user_id"])
    def runtime_db() -> Iterator[Session]:
        """Use the restricted deployment role for seller operations."""
        yield from _runtime_sessions(database)
    client.app.dependency_overrides[get_db] = runtime_db
    review_path = f"{API}/vendor/reviews/{application_id}"
    seller_path = f"{API}/vendor/applications/{application_id}"
    reason = "Provide a complete business address."
    reject_headers = {**reviewer, "X-Step-Up-Grant": _approval_grant(client, reviewer, "vendor.application.reject")}
    decision = client.post(f"{review_path}/reject", headers=reject_headers, json={"reason": reason})
    assert decision.status_code == 200, decision.text
    details = client.get(seller_path, headers=seller).json()
    assert details["review_reason"] == reason
    updated = client.put(f"{seller_path}/business-details", headers=seller, json={
        "expected_version": details["version"], "business_address": "Corrected address, Kathmandu, Nepal",
        "business_registration_no": "DEMO-REG-1", "tax_registration_no": "DEMO-PAN-1",
        "vat_registration_no": "DEMO-VAT-1",
    })
    assert updated.status_code == 200, updated.text
    submitted = client.post(f"{seller_path}/submit", headers=seller, json={"terms_version": "dev-1", "policy_version": 1})
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["review_reason"] is None
    approve_headers = {**reviewer, "X-Step-Up-Grant": _approval_grant(client, reviewer, "vendor.application.approve")}
    decision = client.post(f"{review_path}/approve", headers=approve_headers)
    assert decision.status_code == 200, decision.text
    assert decision.json()["onboarding_status"] == "APPROVED"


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
