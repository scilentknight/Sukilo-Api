"""Define public authentication request and response contracts."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
)

from app.core.identifiers import IdentifierValidationError, normalize_email, normalize_phone_e164
from app.modules.identity.passwords import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH


def validate_password_complexity(password: str) -> str:
    """Require the character classes used by first-party registration."""
    if not (
        any(char.isupper() for char in password)
        and any(char.islower() for char in password)
        and any(char.isdecimal() for char in password)
        and any(
            not char.isalnum() and char.isprintable() and not char.isspace()
            for char in password
        )
    ):
        raise ValueError("Use uppercase, lowercase, a digit, and a special character.")
    return password


RegistrationName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=100,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    ),
]
MarketCode = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{2}$")
]
DeviceMetadata = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00-\x1f\x7f]+$")
]
NewPassword = Annotated[
    str,
    Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH, repr=False),
    AfterValidator(validate_password_complexity),
]
PublicOtpPurpose = Literal[
    "REGISTER", "RESET", "VERIFY_EMAIL", "VERIFY_PHONE", "STEP_UP", "DATA_EXPORT",
]
OTP_EXAMPLE_ID = "48d408c4-5e29-4584-a4bd-4eb1a6b75b63"
OTP_EXAMPLES = {
    "register": {
        "summary": "Verify registration email",
        "value": {"challenge_id": OTP_EXAMPLE_ID, "purpose": "REGISTER", "code": "042681"},
    },
    "reset": {
        "summary": "Verify a password recovery code and receive a grant",
        "value": {"challenge_id": OTP_EXAMPLE_ID, "purpose": "RESET", "code": "042681"},
    },
}


class RegisterRequest(BaseModel):
    """Validate first-party registration input."""

    model_config = ConfigDict(json_schema_extra={"example": {
        "first_name": "Aayush", "last_name": "Sharma", "email": "buyer@example.com",
        "password": "<choose a password>", "country_code": "NP", "locale_code": "en-NP",
    }})

    email: EmailStr = Field(description="Address where Sukilo sends the verification code.")
    first_name: RegistrationName
    last_name: RegistrationName
    phone_e164: str | None = Field(default=None, pattern=r"^\+[1-9][0-9]{1,14}$")
    password: NewPassword
    password_confirmation: str | None = Field(
        default=None, max_length=MAX_PASSWORD_LENGTH, repr=False,
    )
    country_code: MarketCode = Field(description="Copy `code` from GET /api/v1/market/countries.")
    locale_code: str = Field(min_length=2, max_length=32)

    @field_validator("password_confirmation")
    @classmethod
    def check_confirmation(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Reject a supplied confirmation that differs from the password."""
        if value is not None and "password" in info.data and value != info.data["password"]:
            raise ValueError("Passwords do not match.")
        return value

    @field_validator("phone_e164")
    @classmethod
    def check_phone(cls, value: str | None) -> str | None:
        """Validate a supplied international phone against its numbering plan."""
        if value is None:
            return None
        try:
            return normalize_phone_e164(value)
        except IdentifierValidationError as exc:
            raise ValueError("Enter a valid international phone number including its dialing code.") from exc


class OtpRequest(BaseModel):
    """Validate an OTP request."""

    model_config = ConfigDict(json_schema_extra={"example": {
        "identifier": "buyer@example.com", "purpose": "RESET",
        "country_code": "NP", "locale_code": "en-NP",
    }})

    identifier: EmailStr = Field(description="The account email; this endpoint is email-only.")
    purpose: Literal["RESET"]
    country_code: MarketCode
    locale_code: str = Field(min_length=2, max_length=32)


class OtpVerifyRequest(BaseModel):
    """Validate an OTP verification attempt."""

    challenge_id: UUID = Field(description="Copy `challenge_id` from the preceding 202 response.")
    purpose: PublicOtpPurpose
    code: str = Field(pattern=r"^[0-9]{6}$", description="Six-digit code as text. Keep leading zeros.")
    action_class: str | None = Field(
        default=None, min_length=1, max_length=64, validate_default=True,
        description="Required only for STEP_UP; copy the action_class sent when requesting the code.",
    )

    @field_validator("action_class")
    @classmethod
    def require_step_up_action(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Require the original action class for step-up verification."""
        if info.data.get("purpose") == "STEP_UP" and (value is None or not value.strip()):
            raise ValueError("Enter the action_class used to request the step-up code.")
        return value


class VendorOtpVerifyRequest(BaseModel):
    """Verify a code issued by vendor registration or password recovery."""

    model_config = ConfigDict(extra="forbid")

    challenge_id: UUID = Field(description="Copy `challenge_id` from the vendor endpoint's 202 response.")
    purpose: Literal["REGISTER", "RESET"]
    code: str = Field(pattern=r"^[0-9]{6}$", description="Six-digit code as text. Keep leading zeros.")


class OtpResendRequest(BaseModel):
    """Select the pending registration challenge to resend."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"example": {
        "challenge_id": OTP_EXAMPLE_ID, "purpose": "REGISTER",
    }})

    challenge_id: UUID
    purpose: Literal["REGISTER"]


class ChallengeAcceptedResponse(BaseModel):
    """Return an opaque challenge and generic delivery status.

    `dev_code` is present only in development when no SMTP server is configured.
    Production responses omit it.
    """

    model_config = ConfigDict(json_schema_extra={"example": {
        "challenge_id": OTP_EXAMPLE_ID, "message": "If eligible, a verification message was sent.",
    }})

    challenge_id: UUID
    message: str = "If eligible, a verification message was sent."
    dev_code: str | None = Field(
        default=None, description="Development-only code from the local outbox. Omitted otherwise.",
    )


class OtpVerifyResponse(BaseModel):
    """Return the purpose-specific OTP result."""

    verified: bool = True
    grant: str | None = None


class PasswordLoginRequest(BaseModel):
    """Validate credentials and optional device metadata without a market."""

    model_config = ConfigDict(json_schema_extra={"example": {
        "identifier": "admin@example.com", "password": "<your password>",
    }})

    identifier: str = Field(
        min_length=3, max_length=320, description="Registered email address or verified phone number.",
    )
    password: str = Field(min_length=1, max_length=128)
    device_id: Annotated[DeviceMetadata, Field(
        max_length=128, description="Optional opaque ID generated and reused by the client.",
    )] | None = None
    device_name: Annotated[DeviceMetadata, Field(
        max_length=160, description="Optional client-provided session label.",
    )] | None = None

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        """Distinguish a malformed identifier from incorrect login credentials."""
        try:
            return normalize_email(value) if "@" in value else normalize_phone_e164(value)
        except IdentifierValidationError as exc:
            raise ValueError(
                "Enter your registered email address or a verified phone with its dialing code.",
            ) from exc


class LoginRequest(PasswordLoginRequest):
    """Validate sign-in to a market-scoped portal."""

    model_config = ConfigDict(json_schema_extra={"example": {
        "identifier": "buyer@example.com", "password": "<your password>", "country_code": "NP",
    }})

    country_code: MarketCode


class AccessTokenResponse(BaseModel):
    """Return a short-lived bearer token and the session's CSRF value.

    The CSRF cookie is scoped to the API origin, so cross-origin browser
    clients cannot read it; they echo this value in `X-CSRF-Token` instead.
    """

    access_token: str
    token_type: str = "bearer"
    csrf_token: str | None = None


class SocialChallengeResponse(BaseModel):
    """Return one short-lived sign-in challenge and the provider client ID."""

    model_config = ConfigDict(from_attributes=True)

    client_id: str = Field(description="Public web client ID used to initialize the provider SDK.")
    challenge_token: str = Field(description="Keep this secret in the client until the Sukilo login call.")
    nonce: str = Field(description="Pass this exact value as the nonce when starting provider sign-in.")
    expires_in: int = Field(description="Seconds before the challenge expires.")


class SocialLoginRequest(BaseModel):
    """Verify a provider ID token and complete the customer sign-in challenge."""

    model_config = ConfigDict(extra="forbid")

    challenge_token: str = Field(
        pattern=r"^[A-Za-z0-9_-]{43}$", repr=False,
        description="Copy the challenge_token returned by the matching Sukilo challenge call.",
    )
    id_token: str = Field(
        min_length=16, max_length=8192, repr=False,
        description="Google `credential` or Apple `authorization.id_token`; not an access token or code.",
    )
    country_code: MarketCode
    locale_code: str = Field(
        default="en", min_length=2, max_length=32,
        description="Locale enabled for the selected market when creating a customer.",
    )
    first_name: RegistrationName | None = Field(
        default=None, description="Optional given name for new accounts, including Apple’s first-login name.",
    )
    last_name: RegistrationName | None = Field(
        default=None, description="Optional family name for new accounts; existing names are unchanged.",
    )
    device_id: Annotated[DeviceMetadata, Field(max_length=128)] | None = None
    device_name: Annotated[DeviceMetadata, Field(max_length=160)] | None = None


class SocialAccessTokenResponse(AccessTokenResponse):
    """Return the customer session and whether this sign-in created an account."""

    is_new_account: bool


class PasswordForgotRequest(BaseModel):
    """Validate a password recovery request."""

    model_config = ConfigDict(json_schema_extra={"example": {
        "email": "buyer@example.com", "country_code": "NP", "locale_code": "en-NP",
    }})

    email: EmailStr
    country_code: MarketCode
    locale_code: str = Field(min_length=2, max_length=32)


class PasswordResetRequest(BaseModel):
    """Validate a one-time password reset grant."""

    model_config = ConfigDict(json_schema_extra={"example": {
        "grant": "paste-the-full-grant-returned-by-otp-verify",
        "new_password": "<choose a new password>", "locale_code": "en-NP",
    }})

    grant: str = Field(
        min_length=32, max_length=512,
        description="Copy the full `grant` returned by OTP verification with purpose RESET.",
    )
    new_password: NewPassword
    locale_code: str = Field(min_length=2, max_length=32)


class StepUpRequest(BaseModel):
    """Validate a session-bound step-up request."""

    password: str = Field(min_length=1, max_length=128)
    action_class: str = Field(min_length=1, max_length=64)
    locale_code: str = Field(min_length=2, max_length=32)


class RevokeAllRequest(BaseModel):
    """Select whether the current session remains refreshable."""

    keep_current: bool = False


class SessionResponse(BaseModel):
    """Expose safe device and session metadata."""

    session_id: UUID
    device_id: str | None
    device_name: str | None
    issued_at: datetime
    last_used_at: datetime | None
    expires_at: datetime
    is_current: bool


class MessageResponse(BaseModel):
    """Return a generic successful operation message."""

    message: str
