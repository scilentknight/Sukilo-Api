"""Project the authenticated account into a privacy-safe customer profile."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from app.core.auth_context import AuthContext
from app.core.identifiers import (
    IdentifierValidationError,
    normalize_email,
    normalize_phone_e164,
)
from app.modules.customers.identity_ports import (
    ProfileAccountPort,
    ProfilePasswordPort,
    ProfilePreferencePort,
    ProfileSessionPort,
)
from app.modules.customers.service import CustomerServiceError, PreferenceView
from app.modules.identity.types import AccountStatus, AuthPortal


class ProfileUnavailableError(CustomerServiceError):
    """Report that no safe profile can be produced for the principal."""


class ProfileValidationError(CustomerServiceError):
    """Report invalid profile update input."""

    code = "CUSTOMER_PROFILE_INVALID"


class ProfileConflictError(CustomerServiceError):
    """Report a conflicting email or phone without revealing ownership."""

    code = "CUSTOMER_PROFILE_CONFLICT"


class ProfilePasswordError(CustomerServiceError):
    """Report an invalid current password or unusable password state."""

    code = "CUSTOMER_PASSWORD_INVALID"


@dataclass(frozen=True, slots=True)
class CurrentSessionView:
    """Expose the active session and device indicator only."""

    session_id: UUID
    device_id: str | None
    device_name: str | None
    issued_at: datetime
    is_current: bool


@dataclass(frozen=True, slots=True)
class ProfileView:
    """Expose the safe `/me` account projection."""

    user_id: UUID
    status: AccountStatus
    email_masked: str | None
    phone_masked: str | None
    email_verified: bool
    phone_verified: bool
    created_at: datetime
    last_login_at: datetime | None
    preferences: PreferenceView | None
    current_session: CurrentSessionView
    first_name: str | None = None
    last_name: str | None = None
    full_name: str | None = None
    email: str | None = None
    phone_e164: str | None = None
    avatar_url: str | None = None


class ProfileService:
    """Compose account, preference, and session facts for customer self-service."""

    def __init__(
        self,
        *,
        accounts: ProfileAccountPort,
        preferences: ProfilePreferencePort,
        sessions: ProfileSessionPort,
        passwords: ProfilePasswordPort | None = None,
    ) -> None:
        """Initialize profile collaborators."""
        self.accounts = accounts
        self.preferences = preferences
        self.sessions = sessions
        self.passwords = passwords

    def get_profile(self, actor: AuthContext) -> ProfileView:
        """Return the authenticated customer's profile."""
        account = self.accounts.get_by_id(actor.user_id)
        if account is None or account.status != AccountStatus.ACTIVE:
            raise ProfileUnavailableError("Profile is unavailable.")
        current = self._current_session(actor)
        return self._to_view(account, actor, current)

    def update_profile(
        self,
        actor: AuthContext,
        *,
        first_name: str,
        last_name: str,
        email: str | None = None,
        phone_e164: str | None = None,
    ) -> ProfileView:
        """Update the authenticated customer's profile fields (not roles)."""
        account = self.accounts.get_by_id(actor.user_id, for_update=True)
        if account is None or account.status != AccountStatus.ACTIVE:
            raise ProfileUnavailableError("Profile is unavailable.")
        current = self._current_session(actor)

        account.first_name = first_name
        account.last_name = last_name

        if email:
            try:
                normalized = normalize_email(email)
            except IdentifierValidationError as exc:
                raise ProfileValidationError("Enter a valid email address.") from exc
            if account.email != normalized:
                existing = self.accounts.get_by_email(normalized, portal=AuthPortal.CUSTOMER)
                if existing is not None and existing.user_id != account.user_id:
                    raise ProfileConflictError("That email is already in use.")
                account.email = normalized
                account.email_verified_at = None

        if phone_e164 is not None:
            cleaned = str(phone_e164).strip()
            if not cleaned:
                if account.phone_e164 is not None:
                    account.phone_e164 = None
                    account.phone_verified_at = None
            else:
                try:
                    normalized_phone = normalize_phone_e164(cleaned)
                except IdentifierValidationError as exc:
                    raise ProfileValidationError(
                        "Enter a valid international phone number including its dialing code."
                    ) from exc
                if account.phone_e164 != normalized_phone:
                    existing = self.accounts.get_by_phone(
                        normalized_phone, portal=AuthPortal.CUSTOMER,
                    )
                    if existing is not None and existing.user_id != account.user_id:
                        raise ProfileConflictError("That phone number is already in use.")
                    account.phone_e164 = normalized_phone
                    account.phone_verified_at = None

        try:
            self.accounts.flush()
        except IntegrityError as exc:
            raise ProfileConflictError("That email or phone is already in use.") from exc
        return self._to_view(account, actor, current)

    def change_password(
        self,
        actor: AuthContext,
        *,
        current_password: str,
        new_password: str,
    ) -> None:
        """Replace the authenticated customer's password."""
        if self.passwords is None:
            raise ProfileUnavailableError("Profile is unavailable.")
        account = self.accounts.get_by_id(actor.user_id, for_update=True)
        if (
            account is None
            or account.status != AccountStatus.ACTIVE
            or account.password_hash is None
        ):
            raise ProfileUnavailableError("Profile is unavailable.")
        self._current_session(actor)
        if not self.passwords.verify_password(current_password, account.password_hash).valid:
            raise ProfilePasswordError("Current password is incorrect.")
        account.password_hash = self.passwords.hash_password(new_password)
        self.accounts.flush()

    def _to_view(
        self,
        account,
        actor: AuthContext,
        current: CurrentSessionView,
    ) -> ProfileView:
        return ProfileView(
            user_id=account.user_id,
            status=account.status,
            email=account.email,
            phone_e164=account.phone_e164,
            email_masked=mask_email(account.email) if account.email else None,
            phone_masked=mask_phone(account.phone_e164) if account.phone_e164 else None,
            email_verified=account.email_verified_at is not None,
            phone_verified=account.phone_verified_at is not None,
            created_at=account.created_at,
            last_login_at=account.last_login_at,
            first_name=account.first_name,
            last_name=account.last_name,
            full_name=account.full_name,
            avatar_url=getattr(account, "avatar_url", None),
            preferences=self.preferences.get_preferences(actor),
            current_session=current,
        )

    def _current_session(self, actor: AuthContext) -> CurrentSessionView:
        for row in self.sessions.list_owned(actor.user_id):
            if row.session_id == actor.session_id and row.user_id == actor.user_id:
                return CurrentSessionView(
                    session_id=row.session_id,
                    device_id=row.device_id,
                    device_name=row.device_name,
                    issued_at=row.issued_at,
                    is_current=True,
                )
        raise ProfileUnavailableError("Profile is unavailable.")


def mask_email(value: str) -> str:
    """Mask an email address while keeping its domain."""
    local, _, domain = value.partition("@")
    visible = local[:1] if len(local) > 1 else ""
    mask = "***" if visible else "*"
    return f"{visible}{mask}@{domain}"


def mask_phone(value: str) -> str:
    """Mask an E.164 phone number except its final three digits."""
    digits = value.removeprefix("+")
    return f"+{'*' * max(len(digits) - 3, 1)}{digits[-3:]}"
