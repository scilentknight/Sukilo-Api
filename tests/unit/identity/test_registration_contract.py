"""Verify the customer and vendor signup input contract."""

import pytest
from pydantic import ValidationError

from app.modules.identity.schemas import (
    LoginRequest,
    OtpVerifyRequest,
    PasswordResetRequest,
    RegisterRequest,
)
from tests.password_fixtures import make_test_password

MINIMUM_PASSWORD = make_test_password(length=8)
REGISTRATION = {
    "first_name": " Aayush ",
    "last_name": "Sharma",
    "email": "buyer@example.com",
    "password": MINIMUM_PASSWORD,
    "country_code": "NP",
    "locale_code": "en",
}


def test_registration_accepts_trimmed_names_and_eight_character_password() -> None:
    """Keep the supplied names and accept the eight-character minimum."""
    payload = RegisterRequest.model_validate(REGISTRATION)
    assert payload.first_name == "Aayush"
    assert payload.last_name == "Sharma"
    assert payload.password == MINIMUM_PASSWORD


@pytest.mark.parametrize("changes", [
    {"first_name": " "}, {"last_name": ""}, {"password": MINIMUM_PASSWORD[:-1]},
    {"password": MINIMUM_PASSWORD.lower()}, {"password": MINIMUM_PASSWORD.upper()},
    {"password": MINIMUM_PASSWORD[:3] + "a" + MINIMUM_PASSWORD[4:]},
    {"password": "".join("a" if char.isdigit() else char for char in MINIMUM_PASSWORD)},
    {"password_confirmation": MINIMUM_PASSWORD + "a"},
    {"country_code": "1P"}, {"phone_e164": "0501234567"},
    {"phone_e164": "+971501234567 ext 1"},
])
def test_registration_rejects_invalid_input(changes: dict[str, str]) -> None:
    """Reject malformed signup fields and mismatched passwords."""
    with pytest.raises(ValidationError):
        RegisterRequest.model_validate(REGISTRATION | changes)


def test_reset_accepts_eight_character_password() -> None:
    """Apply the same minimum to password recovery."""
    payload = PasswordResetRequest(grant="x" * 32, new_password=MINIMUM_PASSWORD, locale_code="en")
    assert payload.new_password == MINIMUM_PASSWORD


def test_login_example_keeps_device_metadata_optional() -> None:
    """Show the minimum Swagger payload and reject malformed supplied metadata."""
    schema = LoginRequest.model_json_schema()
    example = schema["example"]
    assert set(example) == {"identifier", "password", "country_code"}
    assert example["password"] == "<your password>"
    payload = example | {"password": MINIMUM_PASSWORD}
    request = LoginRequest.model_validate(payload | {"country_code": "np"})
    assert request.country_code == "NP"
    assert request.device_id is None and request.device_name is None
    with pytest.raises(ValidationError):
        LoginRequest.model_validate(payload | {"device_name": " \t "})


def test_otp_requires_six_ascii_digits_and_preserves_leading_zero() -> None:
    """Treat the verification code as a fixed-width string."""
    payload = {"challenge_id": "48d408c4-5e29-4584-a4bd-4eb1a6b75b63", "purpose": "REGISTER"}
    assert OtpVerifyRequest.model_validate(payload | {"code": "012345"}).code == "012345"
    with pytest.raises(ValidationError):
        OtpVerifyRequest.model_validate(payload | {"code": "٠١٢٣٤٥"})
