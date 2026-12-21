"""Apply account, registration, authentication, and recovery rules."""

from collections.abc import Callable
from datetime import datetime, timedelta
from math import ceil
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError

from app.core.identifiers import (
    IdentifierValidationError,
    new_uuid,
    normalize_email,
    normalize_phone_e164,
)
from app.core.security import DigestService
from app.modules.identity.events import SecurityEventRecorder
from app.modules.identity.grants import AuthGrantService
from app.modules.identity.models import AuthIdentity, UserAccount
from app.modules.identity.notifications import (
    NotificationSender,
    SecurityNotification,
)
from app.modules.identity.otp import OtpCodeInvalidError, OtpError, OtpService
from app.modules.identity.passwords import PasswordHasher
from app.modules.identity.rate_limits import RateLimitExceeded, RateLimitPolicy, RateLimiter
from app.modules.identity.sessions import SessionService, TokenPair
from app.modules.identity.types import (
    AccountStatus,
    AuthPortal,
    AuthProvider,
    GrantPurpose,
    OtpChannel,
    OtpPurpose,
)
from app.ports.country import CountryReader

_REGISTRATION_RESEND_INTERVAL = timedelta(seconds=30)
_REGISTRATION_LOCK_INTERVAL = timedelta(minutes=5)


class AccountRepositoryProtocol(Protocol):
    """Describe persistence required by the account service."""

    def get_by_id(
        self,
        user_id: UUID,
        *,
        for_update: bool = False,
    ) -> UserAccount | None:
        """Return an account by ID."""
        ...

    def identifier_exists(
        self,
        email: str | None,
        phone_e164: str | None,
        *,
        portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> bool:
        """Return whether an identifier already exists."""
        ...

    def get_by_email(
        self,
        email: str,
        *,
        for_update: bool = False,
        portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> UserAccount | None:
        """Return an account by normalized email."""
        ...

    def get_by_phone(
        self, phone_e164: str, *, portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> UserAccount | None:
        """Return an account by normalized phone."""
        ...

    def add(self, account: UserAccount) -> None:
        """Stage an account."""
        ...

    def add_identity(self, identity: AuthIdentity) -> None:
        """Stage an authentication identity."""
        ...

    def flush(self) -> None:
        """Flush staged changes without committing."""
        ...


class AccountServiceError(Exception):
    """Represent a safe account-domain error."""

    def __init__(self, code: str, message: str) -> None:
        """Initialize a safe domain error.

        Args:
            code: Stable machine-readable error code.
            message: PII-free diagnostic message.
        """
        self.code = code
        super().__init__(message)


class AccountValidationError(AccountServiceError):
    """Report invalid account input or state."""


class AccountConflictError(AccountServiceError):
    """Report an account uniqueness conflict safely."""


class AccountNotFoundError(AccountServiceError):
    """Report an unavailable account without exposing identifiers."""


class AccountService:
    """Manage canonical user accounts without committing transactions."""

    def __init__(self, repository: AccountRepositoryProtocol) -> None:
        """Initialize the account service.

        Args:
            repository: Account persistence implementation.
        """
        self.repository = repository

    def create_pending_local_account(
        self,
        *,
        email: str,
        phone_e164: str | None,
        password_hash: str,
        first_name: str | None = None,
        last_name: str | None = None,
        portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> UserAccount:
        """Create a pending account and local authentication identity.

        Args:
            email: Required email address.
            phone_e164: Optional phone number.
            password_hash: Precomputed password hash.
            first_name: Given name, when supplied.
            last_name: Family name, when supplied.
            portal: Identity namespace to register in.

        Returns:
            Staged pending account.

        Raises:
            AccountValidationError: If required credentials are missing or
                invalid.
            AccountConflictError: If an identifier is already registered.
        """
        if not email.strip() or not password_hash:
            raise AccountValidationError(
                "IAM_REGISTRATION_CREDENTIALS_REQUIRED",
                "Email and password credentials are required.",
            )
        try:
            normalized_email = normalize_email(email)
            normalized_phone = (
                normalize_phone_e164(phone_e164)
                if phone_e164 is not None
                else None
            )
        except IdentifierValidationError as exc:
            raise AccountValidationError(
                "IAM_IDENTIFIER_INVALID",
                "An account identifier is invalid.",
            ) from exc
        if self.repository.identifier_exists(normalized_email, normalized_phone, portal=portal):
            raise AccountConflictError(
                "IAM_IDENTIFIER_CONFLICT",
                "An account with the supplied identifier already exists.",
            )
        user_id = new_uuid()
        account = UserAccount(
            user_id=user_id,
            portal=portal,
            email=normalized_email,
            phone_e164=normalized_phone,
            password_hash=password_hash,
            first_name=first_name,
            last_name=last_name,
            status=AccountStatus.PENDING,
        )
        identity = AuthIdentity(
            auth_identity_id=new_uuid(),
            user_id=user_id,
            provider=AuthProvider.LOCAL,
            provider_subject=str(user_id),
        )
        self.repository.add(account)
        self.repository.add_identity(identity)
        try:
            self.repository.flush()
        except IntegrityError:
            raise AccountConflictError(
                "IAM_IDENTIFIER_CONFLICT",
                "An account with the supplied identifier already exists.",
            ) from None
        return account

    def get_account(self, user_id: UUID) -> UserAccount:
        """Return an account by ID.

        Args:
            user_id: Stable account identifier.

        Returns:
            Matching account.

        Raises:
            AccountNotFoundError: If no account exists.
        """
        account = self.repository.get_by_id(user_id)
        if account is None:
            raise AccountNotFoundError(
                "IAM_ACCOUNT_NOT_FOUND",
                "Account is unavailable.",
            )
        return account

    def assert_account_can_authenticate(self, account: UserAccount) -> None:
        """Require an active account for authentication.

        Args:
            account: Account being authenticated.

        Raises:
            AccountValidationError: If the account is not active.
        """
        if account.status != AccountStatus.ACTIVE:
            raise AccountValidationError(
                "IAM_ACCOUNT_UNAVAILABLE",
                "Account cannot authenticate.",
            )


class RegistrationService:
    """Coordinate country-aware account registration and verification."""

    def __init__(
        self,
        *,
        accounts: AccountService,
        account_repository: AccountRepositoryProtocol,
        passwords: PasswordHasher,
        otp: OtpService,
        countries: CountryReader,
        clock: Callable[[], datetime],
        resend_interval: timedelta = _REGISTRATION_RESEND_INTERVAL,
    ) -> None:
        """Initialize registration dependencies."""
        self.accounts = accounts
        self.account_repository = account_repository
        self.passwords = passwords
        self.otp = otp
        self.countries = countries
        self.clock = clock
        self.resend_interval = resend_interval

    def register(
        self,
        *,
        email: str,
        phone_e164: str | None,
        password: str,
        country_code: str,
        locale_code: str,
        first_name: str | None = None,
        last_name: str | None = None,
        portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> UUID:
        """Create a pending account and send an email verification OTP."""
        self._require_registration_market(country_code, locale_code)
        try:
            normalized_email = normalize_email(email)
            normalized_phone = normalize_phone_e164(phone_e164) if phone_e164 else None
        except IdentifierValidationError as exc:
            raise AccountValidationError(
                "IAM_IDENTIFIER_INVALID",
                "An account identifier is invalid.",
            ) from exc
        existing = self.account_repository.get_by_email(
            normalized_email,
            for_update=True,
            portal=portal,
        )
        password_hash = self.passwords.hash_password(password)
        if existing is not None and existing.status != AccountStatus.PENDING:
            return uuid4()
        if normalized_phone:
            owner = self.account_repository.get_by_phone(normalized_phone, portal=portal)
            if owner is not None and (existing is None or owner.user_id != existing.user_id):
                return uuid4()
        now = self.clock()
        if existing is not None:
            self._check_registration_timing(existing, now, sending=True)
            existing.password_hash = password_hash
            if existing.phone_e164 != normalized_phone:
                existing.phone_verified_at = None
            existing.phone_e164 = normalized_phone
            existing.first_name, existing.last_name = first_name, last_name
            account = existing
        else:
            account = self.accounts.create_pending_local_account(
                email=normalized_email,
                phone_e164=normalized_phone,
                password_hash=password_hash,
                first_name=first_name,
                last_name=last_name,
                portal=portal,
            )
        return self._send_registration_otp(account, normalized_email, locale_code, now, portal)

    def _require_registration_market(self, country_code: str, locale_code: str) -> None:
        try:
            country = self.countries.resolve_country(country_code)
            if self.countries.is_operation_enabled(
                country.country_id, "REGISTER",
            ) and self.countries.is_locale_enabled(country.country_id, locale_code):
                return
        except KeyError:
            pass
        raise AccountValidationError(
            "IAM_MARKET_UNAVAILABLE",
            "Registration is unavailable in the selected market.",
        )

    def _pending_registration(self, otp_id: UUID, portal: AuthPortal) -> tuple[UserAccount, str]:
        user_id = self.otp.repository.get_user_id(otp_id)
        account = None if user_id is None else self.account_repository.get_by_id(
            user_id, for_update=True,
        )
        if (account is None or account.portal != portal or account.status != AccountStatus.PENDING
                or not account.email or account.registration_otp_id not in {None, otp_id}):
            raise AccountValidationError(
                "IAM_REGISTRATION_INVALID", "Registration challenge is unavailable.",
            )
        return account, account.email

    def _send_registration_otp(
        self, account: UserAccount, email: str, locale_code: str, now: datetime,
        portal: AuthPortal,
    ) -> UUID:
        otp_id = self.otp.request(
            user_id=account.user_id, destination=email, channel=OtpChannel.EMAIL,
            purpose=portal.registration_purpose, locale_code=locale_code,
        )
        account.registration_otp_id = otp_id
        account.registration_otp_sent_at = now
        account.registration_locale_code = locale_code
        self.account_repository.flush()
        return otp_id

    def _check_registration_timing(
        self, account: UserAccount, now: datetime, *, sending: bool,
    ) -> None:
        locked_until = account.registration_otp_locked_until
        if locked_until is not None:
            if locked_until > now:
                raise RateLimitExceeded(ceil((locked_until - now).total_seconds()))
            account.registration_otp_locked_until = None
            account.registration_otp_failures = 0
        sent_at = account.registration_otp_sent_at
        if sending and sent_at is not None:
            remaining = (sent_at + self.resend_interval - now).total_seconds()
            if remaining > 0:
                raise RateLimitExceeded(ceil(remaining))

    def resend_registration_otp(
        self, challenge_id: UUID, *, portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> UUID:
        """Resend the current registration OTP after the cooldown."""
        account, email = self._pending_registration(challenge_id, portal)
        challenge = self.otp.repository.get_for_update(challenge_id)
        if (challenge is None or challenge.purpose != portal.registration_purpose
                or challenge.channel != OtpChannel.EMAIL
                or challenge.invalidated_at is not None or challenge.verified_at is not None
                or challenge.destination_hash != self.otp.digests.digest("otp-destination", email)):
            raise OtpError("Registration challenge is unavailable.")
        now = self.clock()
        self._check_registration_timing(account, now, sending=True)
        return self._send_registration_otp(
            account, email, account.registration_locale_code or "en", now, portal,
        )

    def verify_registration(
        self, otp_id: UUID, code: str, *, portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> UserAccount:
        """Verify registration email and activate an eligible account."""
        account, email = self._pending_registration(otp_id, portal)
        now = self.clock()
        self._check_registration_timing(account, now, sending=False)
        try:
            self.otp.verify(
                otp_id, portal.registration_purpose, code,
                expected_user_id=account.user_id, expected_destination=email,
            )
        except OtpCodeInvalidError:
            account.registration_otp_failures = (account.registration_otp_failures or 0) + 1
            if account.registration_otp_failures >= self.otp.max_attempts:
                account.registration_otp_locked_until = now + _REGISTRATION_LOCK_INTERVAL
            self.account_repository.flush()
            raise
        account.email_verified_at = now
        account.status = AccountStatus.ACTIVE
        account.registration_otp_id = None
        account.registration_otp_failures = 0
        account.registration_otp_sent_at = None
        account.registration_locale_code = None
        self.account_repository.flush()
        return account


class AuthenticationService:
    """Authenticate portal-specific accounts and create refresh sessions."""

    def __init__(
        self,
        *,
        account_repository: AccountRepositoryProtocol,
        passwords: PasswordHasher,
        sessions: SessionService,
        clock: Callable[[], datetime],
        dummy_password_hash: str,
        countries: CountryReader | None = None,
        digests: DigestService | None = None,
        rate_limiter: RateLimiter | None = None,
        events: SecurityEventRecorder | None = None,
    ) -> None:
        """Initialize authentication dependencies."""
        self.account_repository = account_repository
        self.passwords = passwords
        self.sessions = sessions
        self.clock = clock
        self.dummy_password_hash = dummy_password_hash
        self.countries = countries
        self.digests = digests
        self.rate_limiter = rate_limiter
        self.events = events

    def login(
        self,
        *,
        identifier: str,
        password: str,
        country_code: str | None = None,
        device_id: str | None,
        device_name: str | None,
        ip_hash: str | None,
        user_agent_hash: str | None,
        portal: AuthPortal = AuthPortal.CUSTOMER,
        permitted: Callable[[UserAccount], bool] | None = None,
    ) -> TokenPair:
        """Authenticate one identifier without revealing account existence."""
        self.require_login_market(country_code)
        account = self.verify_credentials(
            identifier, password, ip_hash, portal, AccountStatus.ACTIVE, permitted,
        )
        return self.start_password_session(
            account, device_id=device_id, device_name=device_name,
            ip_hash=ip_hash, user_agent_hash=user_agent_hash,
        )

    def require_login_market(self, country_code: str | None) -> None:
        """Check that the requested market allows authentication."""
        if self.countries is not None and country_code is not None:
            try:
                country = self.countries.resolve_country(country_code)
                enabled = self.countries.is_operation_enabled(country.country_id, "LOGIN")
            except KeyError:
                enabled = False
            if not enabled:
                raise AccountValidationError(
                    "IAM_MARKET_UNAVAILABLE",
                    "Authentication is unavailable in the selected market.",
                )

    def start_password_session(
        self, account: UserAccount, *, device_id: str | None, device_name: str | None,
        ip_hash: str | None, user_agent_hash: str | None,
    ) -> TokenPair:
        """Issue a standard IAM session for an active, verified account."""
        if account.status != AccountStatus.ACTIVE:
            raise AccountValidationError("AUTH_INVALID_CREDENTIALS", "Authentication credentials are invalid.")
        now = self.clock()
        account.last_login_at = now
        self.account_repository.flush()
        self._emit_login("iam.login.succeeded")
        return self.sessions.create(
            account=account,
            authentication_methods=("password",),
            authenticated_at=now,
            device_id=device_id,
            device_name=device_name,
            ip_hash=ip_hash,
            user_agent_hash=user_agent_hash,
        )

    def verify_credentials(
        self, identifier: str, password: str, ip_hash: str | None, portal: AuthPortal,
        required_status: AccountStatus | frozenset[AccountStatus],
        permitted: Callable[[UserAccount], bool] | None = None,
    ) -> UserAccount:
        """Verify credentials with normal rate limits before granting any session."""
        statuses = frozenset({required_status}) if isinstance(required_status, AccountStatus) else required_status
        self._check_login_limits(identifier, ip_hash, portal)
        account = self._find_account(identifier, portal)
        encoded_hash = (
            account.password_hash
            if account is not None and account.password_hash is not None
            else self.dummy_password_hash
        )
        verification = self.passwords.verify_password(password, encoded_hash)
        if (
            account is None
            or account.password_hash is None
            or not verification.valid
            or account.status not in statuses
            or (permitted is not None and not permitted(account))
        ):
            self._emit_login("iam.login.failed")
            raise AccountValidationError(
                "AUTH_INVALID_CREDENTIALS",
                "Authentication credentials are invalid.",
            )
        if verification.needs_rehash:
            account.password_hash = self.passwords.hash_password(password)
        return account

    def _check_login_limits(
        self,
        identifier: str,
        ip_hash: str | None,
        portal: AuthPortal,
    ) -> None:
        if self.rate_limiter is None or self.digests is None:
            return
        identifier_hash = self.digests.digest(
            "login-identifier",
            identifier.casefold(),
        )
        policy = RateLimitPolicy(limit=10, window=timedelta(minutes=15))
        prefix = "login" if portal == AuthPortal.CUSTOMER else f"{portal.value}:login"
        self.rate_limiter.check(f"{prefix}:identifier:{identifier_hash}", policy)
        if ip_hash is not None:
            self.rate_limiter.check(f"login:ip:{ip_hash}", policy)

    def _emit_login(self, action: str) -> None:
        """Emit a login outcome without the submitted identifier."""
        if self.events is None:
            return
        outcome = action.rsplit(".", 1)[-1].upper()
        self.events.record_signal(
            action,
            uuid4(),
            attributes={"channel": "PASSWORD", "reason_code": outcome},
        )

    def _find_account(self, identifier: str, portal: AuthPortal) -> UserAccount | None:
        try:
            if "@" in identifier:
                return self.account_repository.get_by_email(
                    normalize_email(identifier), portal=portal,
                )
            account = self.account_repository.get_by_phone(
                normalize_phone_e164(identifier), portal=portal,
            )
            return account if account and account.phone_verified_at is not None else None
        except IdentifierValidationError:
            return None


class PasswordRecoveryService:
    """Coordinate enumeration-safe password recovery and session revocation."""

    def __init__(
        self,
        *,
        account_repository: AccountRepositoryProtocol,
        passwords: PasswordHasher,
        otp: OtpService,
        grants: AuthGrantService,
        sessions: SessionService,
        notifications: NotificationSender,
        reset_ttl: timedelta,
        countries: CountryReader | None = None,
        events: SecurityEventRecorder | None = None,
    ) -> None:
        """Initialize password recovery dependencies."""
        self.account_repository = account_repository
        self.passwords = passwords
        self.otp = otp
        self.grants = grants
        self.sessions = sessions
        self.notifications = notifications
        self.reset_ttl = reset_ttl
        self.countries = countries
        self.events = events

    def request(
        self,
        *,
        email: str,
        locale_code: str,
        country_code: str | None = None,
        portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> UUID:
        """Request password recovery without exposing account existence."""
        if self.countries is not None and country_code is not None:
            try:
                country = self.countries.resolve_country(country_code)
            except KeyError:
                return new_uuid()
            if not self.countries.is_operation_enabled(
                country.country_id,
                "RESET_PASSWORD",
            ) or not self.countries.is_locale_enabled(
                country.country_id,
                locale_code,
            ):
                return new_uuid()
        try:
            normalized = normalize_email(email)
        except IdentifierValidationError:
            return new_uuid()
        account = self.account_repository.get_by_email(normalized, portal=portal)
        if account is None or account.status != AccountStatus.ACTIVE:
            return new_uuid()
        return self.otp.request(
            user_id=account.user_id,
            destination=normalized,
            channel=OtpChannel.EMAIL,
            purpose=portal.reset_purpose,
            locale_code=locale_code,
        )

    def verify(
        self,
        *,
        otp_id: UUID,
        code: str,
        correlation_id: UUID,
        portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> str:
        """Exchange a verified reset OTP for a one-time grant."""
        challenge = self.otp.verify(otp_id, portal.reset_purpose, code)
        self._require_reset_account(challenge.user_id, portal)
        return self.grants.create(
            user_id=challenge.user_id,
            session_id=None,
            purpose=GrantPurpose.RESET_PASSWORD,
            action_class=portal.reset_action,
            subject_hash=None,
            authentication_methods=["otp"],
            correlation_id=correlation_id,
            ttl=self.reset_ttl,
        )

    def reset(
        self,
        *,
        raw_grant: str,
        new_password: str,
        locale_code: str,
        portal: AuthPortal = AuthPortal.CUSTOMER,
    ) -> None:
        """Consume a reset grant, change password, and revoke sessions."""
        grant = self.grants.consume(
            raw_grant,
            user_id=None,
            session_id=None,
            purpose=GrantPurpose.RESET_PASSWORD,
            action_class=portal.reset_action,
            subject_hash=None,
        )
        account = self._require_reset_account(grant.user_id, portal, for_update=True)
        account.password_hash = self.passwords.hash_password(new_password)
        self.sessions.revoke_all(account.user_id)
        self.account_repository.flush()
        if self.events is not None:
            self.events.record(
                action="iam.password.changed",
                resource_type="user_account",
                resource_id=account.user_id,
                actor_user_id=account.user_id,
                after_data={"reason_code": "PASSWORD_RESET"},
            )
        if account.email is not None:
            self.notifications.send_security(
                SecurityNotification(
                    destination=account.email,
                    event_code="PASSWORD_RESET",
                    locale_code=locale_code,
                )
            )

    def _require_reset_account(
        self, user_id: UUID | None, portal: AuthPortal, *, for_update: bool = False,
    ) -> UserAccount:
        account = self.account_repository.get_by_id(user_id, for_update=for_update) if user_id else None
        if account is None or account.status != AccountStatus.ACTIVE or account.portal != portal:
            raise AccountValidationError("AUTH_RESET_INVALID", "Password reset is unavailable.")
        return account
