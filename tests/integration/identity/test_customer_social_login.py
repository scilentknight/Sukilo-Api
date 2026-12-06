"""Verify the customer social flow with signed test tokens and PostgreSQL."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.modules.customers.profile import mask_email
from app.modules.identity.social_tokens import SocialTokenVerifier
from tests.integration.vendor.test_market_registration import (
    Clock,
    _login,
    _register,
    _verify,
    client_and_clock,
    market_database,
)
from tests.password_fixtures import make_test_password

_API = "/api/v1/auth/social"
_CLIENTS = {"google": "web.apps.googleusercontent.com", "apple": "com.sukilo.web"}
_ISSUERS = {"google": "https://accounts.google.com", "apple": "https://appleid.apple.com"}


@pytest.fixture()
def social_client(
    client_and_clock: tuple[TestClient, Clock], monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, Clock, rsa.RSAPrivateKey]:
    """Keep HTTP/JWKS offline while exercising real JWT and repository behavior."""
    client, clock = client_and_clock
    builder = client.app.state.identity_application_factory
    builder.social_verifier = SocialTokenVerifier(
        google_client_id=_CLIENTS["google"], apple_client_id=_CLIENTS["apple"],
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(jwt.PyJWKClient, "get_signing_key", lambda *_: SimpleNamespace(key=key.public_key()))
    return client, clock, key


def _challenge(client: TestClient, provider: str) -> dict[str, str]:
    response = client.post(f"{_API}/{provider}/challenge")
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["client_id"] == _CLIENTS[provider]
    return response.json()


def _payload(
    provider: str, key: rsa.RSAPrivateKey, challenge: dict[str, str],
    subject: str, email: str, **overrides: str | bool | int,
) -> dict[str, str]:
    now = datetime.now(UTC)
    claims = {
        "iss": _ISSUERS[provider], "aud": _CLIENTS[provider],
        "iat": now, "exp": now + timedelta(minutes=5),
        "sub": subject, "nonce": challenge["nonce"],
        "email": email, "email_verified": "true" if provider == "apple" else True,
        "given_name": "Demo", "family_name": "Customer",
    }
    return {
        "country_code": "NP", "locale_code": "en-NP",
        "challenge_token": challenge["challenge_token"],
        "id_token": jwt.encode(claims | overrides, key, algorithm="RS256", headers={"kid": "test-key"}),
    }


@pytest.mark.parametrize("provider,domain", [("google", "gmail.com"), ("apple", "privaterelay.appleid.com")])
def test_social_signup_and_repeat_login(
    social_client: tuple[TestClient, Clock, rsa.RSAPrivateKey], provider: str, domain: str,
) -> None:
    """Create one customer, reject replay, and sign in again by stable subject."""
    client, _, key = social_client
    subject = uuid4().hex
    email = f"demo-{subject}@{domain}"
    route = f"{_API}/{provider}/login"
    payload = _payload(provider, key, _challenge(client, provider), subject, email)
    signup = client.post(route, json=payload | {"first_name": "Aayush"})
    assert signup.status_code == 200, signup.text
    assert signup.json()["is_new_account"] is True
    assert "sukilo_refresh" in signup.cookies
    assert signup.headers["Cache-Control"] == "no-store"
    profile = client.get("/api/v1/me", headers={"Authorization": f"Bearer {signup.json()['access_token']}"})
    assert profile.status_code == 200, profile.text
    assert profile.json()["email_masked"] == mask_email(email)
    assert profile.json()["email_verified"] is True
    assert profile.json()["first_name"] == "Aayush"
    assert client.post(route, json=payload).status_code == 401
    other_email = f"changed-{subject}@{domain}"
    repeat = client.post(route, json=_payload(provider, key, _challenge(client, provider), subject, other_email))
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["is_new_account"] is False
    current = client.get("/api/v1/me", headers={"Authorization": f"Bearer {repeat.json()['access_token']}"})
    assert current.json()["user_id"] == profile.json()["user_id"]
    assert current.json()["email_masked"] == profile.json()["email_masked"]


def test_social_login_does_not_link_an_existing_email(
    social_client: tuple[TestClient, Clock, rsa.RSAPrivateKey],
) -> None:
    """Reject the same email from an unrelated provider subject."""
    client, _, key = social_client
    email = f"existing-{uuid4().hex}@gmail.com"
    register = client.post("/api/v1/auth/register", json={
        "first_name": "Demo", "last_name": "Buyer", "email": email, "password": make_test_password(),
        "country_code": "NP", "locale_code": "en-NP",
    })
    assert register.status_code == 202, register.text
    challenge = _challenge(client, "google")
    response = client.post(f"{_API}/google/login", json=_payload("google", key, challenge, uuid4().hex, email))
    assert response.status_code == 409, response.text
    assert "access_token" not in response.json()


def test_social_signup_does_not_use_matching_seller_account(
    social_client: tuple[TestClient, Clock, rsa.RSAPrivateKey],
) -> None:
    """Create a customer even when that email belongs to a verified seller."""
    client, _, key = social_client
    subject = uuid4().hex
    email = f"seller-{subject}@gmail.com"
    signup = _register(client, email, vendor=True)
    assert _verify(client, signup, "REGISTER", vendor=True).status_code == 200
    seller = client.get("/api/v1/me", headers=_login(client, email, vendor=True)).json()
    challenge = _challenge(client, "google")
    response = client.post(f"{_API}/google/login", json=_payload("google", key, challenge, subject, email))
    assert response.status_code == 200, response.text
    assert response.json()["is_new_account"] is True
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    buyer = client.get("/api/v1/me", headers=headers).json()
    assert buyer["user_id"] != seller["user_id"]


@pytest.mark.parametrize("override", [
    {"nonce": "incorrect-nonce"},
    {"aud": "not-the-configured-client"},
    {"iss": "https://incorrect.example"},
    {"exp": 1},
    {"azp": "other-app"},
])
def test_social_login_rejects_mismatched_claims(
    social_client: tuple[TestClient, Clock, rsa.RSAPrivateKey],
    override: dict[str, str | int],
) -> None:
    """Fail closed for mismatched nonce, audience, issuer, expiration, or authorized party."""
    client, _, key = social_client
    challenge = _challenge(client, "google")
    body = _payload("google", key, challenge, uuid4().hex, "demo@gmail.com", **override)
    response = client.post(f"{_API}/google/login", json=body)
    assert response.status_code == 401
    assert body["id_token"] not in response.text


def test_social_login_requires_live_challenge_and_trusted_email(
    social_client: tuple[TestClient, Clock, rsa.RSAPrivateKey],
) -> None:
    """Reject expired challenges and Google claims that cannot verify a new email."""
    client, clock, key = social_client
    challenge = _challenge(client, "google")
    expired = _payload("google", key, challenge, uuid4().hex, "demo@gmail.com")
    clock.advance(301)
    assert client.post(f"{_API}/google/login", json=expired).status_code == 401
    fresh = _challenge(client, "google")
    unauthorized = _payload("google", key, fresh, uuid4().hex, "demo@other.example")
    assert client.post(f"{_API}/google/login", json=unauthorized).status_code == 422


def test_social_login_rejects_an_untrusted_key_and_wrong_provider(
    social_client: tuple[TestClient, Clock, rsa.RSAPrivateKey],
) -> None:
    """Keep signing keys and challenges scoped to the selected provider."""
    client, _, key = social_client
    challenge = _challenge(client, "google")
    untrusted_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    invalid = _payload("google", untrusted_key, challenge, uuid4().hex, "demo@gmail.com")
    assert client.post(f"{_API}/google/login", json=invalid).status_code == 401
    wrong_provider = _payload("apple", key, challenge, uuid4().hex, "test@privaterelay.appleid.com")
    assert client.post(f"{_API}/apple/login", json=wrong_provider).status_code == 401


def test_social_login_is_disabled_without_a_client_id(
    client_and_clock: tuple[TestClient, Clock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject disabled sign-in without affecting existing password flows."""
    client, _ = client_and_clock
    builder = client.app.state.identity_application_factory
    monkeypatch.setattr(
        builder, "social_verifier", SocialTokenVerifier(google_client_id=None, apple_client_id=None),
    )
    response = client.post(f"{_API}/apple/challenge")
    assert response.status_code == 503
    assert response.json()["detail"] == "This sign-in provider is not configured."
