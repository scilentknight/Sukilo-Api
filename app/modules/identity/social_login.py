"""Create customer accounts and sessions from verified provider identities."""

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from app.core.security import generate_opaque_token
from app.modules.identity.models import AuthIdentity, UserAccount
from app.modules.identity.models.social_challenge import SocialChallenge
from app.modules.identity.rate_limits import RateLimiter, RateLimitPolicy
from app.modules.identity.repository import AccountRepository, SocialChallengeRepository
from app.modules.identity.sessions import SessionService, TokenPair
from app.modules.identity.social_tokens import (
    SocialIdentity,
    SocialProvider,
    SocialTokenInvalid,
    SocialTokenVerifier,
)
from app.modules.identity.types import AccountStatus, AuthProvider
from app.ports.country import CountryReader

_CHALLENGE_TTL = timedelta(minutes=5)
_REQUEST_LIMIT = RateLimitPolicy(limit=30, window=timedelta(minutes=5))


class SocialEmailConflict(Exception):
    """Report an email that must use its existing sign-in method."""


class SocialEmailUnverified(Exception):
    """Report a new provider account without a trusted email address."""


class SocialMarketUnavailable(Exception):
    """Report that the selected market or locale does not allow this action."""


@dataclass(frozen=True, slots=True)
class SocialStart:
    """Return a short-lived sign-in challenge and the public client ID."""

    client_id: str
    challenge_token: str
    nonce: str
    expires_in: int


@dataclass(frozen=True, slots=True)
class SocialLoginCommand:
    """Carry one browser token exchange with optional profile details."""

    provider: SocialProvider
    challenge_token: str
    id_token: str
    country_code: str
    locale_code: str
    ip_hash: str
    user_agent_hash: str
    first_name: str | None = None
    last_name: str | None = None
    device_id: str | None = None
    device_name: str | None = None


class SocialLoginService:
    """Verify one sign-in challenge and issue a regular customer session."""

    def __init__(
        self, *, verifier: SocialTokenVerifier, challenges: SocialChallengeRepository,
        accounts: AccountRepository, sessions: SessionService, countries: CountryReader,
        rate_limiter: RateLimiter, clock: Callable[[], datetime],
    ) -> None:
        """Bind provider keys and account/session repositories."""
        self.verifier = verifier
        self.challenges = challenges
        self.accounts = accounts
        self.sessions = sessions
        self.countries = countries
        self.rate_limiter = rate_limiter
        self.clock = clock

    def start(self, provider: SocialProvider, ip_hash: str) -> SocialStart:
        """Start a sign-in attempt without consuming a provider credential."""
        client_id = self.verifier.client_id(provider)
        self.rate_limiter.check(f"social:start:{ip_hash}", _REQUEST_LIMIT)
        now = self.clock()
        token, nonce = generate_opaque_token(), generate_opaque_token()
        self.challenges.add(SocialChallenge(
            token_digest=_digest(token), nonce_digest=_digest(nonce),
            provider=provider.value, expires_at=now + _CHALLENGE_TTL,
        ), now)
        return SocialStart(client_id, token, nonce, int(_CHALLENGE_TTL.total_seconds()))

    def login(self, command: SocialLoginCommand) -> tuple[TokenPair, bool]:
        """Sign in by provider subject or create a customer on first use."""
        self.verifier.client_id(command.provider)
        self.rate_limiter.check(f"social:login:{command.ip_hash}", _REQUEST_LIMIT)
        self._require_market(command, "LOGIN")
        identity = self._verify_challenge(command)
        provider = AuthProvider(command.provider.value.upper())
        user_id = self.accounts.get_provider_user_id(provider, identity.subject)
        is_new = user_id is None
        account = (
            self._create_customer(command, provider, identity)
            if user_id is None else self.accounts.get_by_id(user_id, for_update=True)
        )
        if account is None or account.status != AccountStatus.ACTIVE:
            raise SocialTokenInvalid
        now = self.clock()
        account.last_login_at = now
        pair = self.sessions.create(
            account=account, authentication_methods=(command.provider.value,),
            authenticated_at=now, device_id=command.device_id, device_name=command.device_name,
            ip_hash=command.ip_hash, user_agent_hash=command.user_agent_hash,
        )
        return pair, is_new

    def _verify_challenge(self, command: SocialLoginCommand) -> SocialIdentity:
        key = _digest(command.challenge_token)
        provider = command.provider
        nonce_digest = self.challenges.nonce_digest(key, provider.value, self.clock())
        if nonce_digest is None:
            raise SocialTokenInvalid
        identity = self.verifier.verify(provider, command.id_token)
        if not hmac.compare_digest(nonce_digest, _digest(identity.nonce)):
            raise SocialTokenInvalid
        if not self.challenges.consume(key, provider.value, self.clock()):
            raise SocialTokenInvalid
        return identity

    def _create_customer(
        self, command: SocialLoginCommand, provider: AuthProvider, identity: SocialIdentity,
    ) -> UserAccount:
        self._require_market(command, "REGISTER")
        if identity.email is None:
            raise SocialEmailUnverified
        if self.accounts.get_by_email(identity.email) is not None:
            raise SocialEmailConflict
        account = UserAccount(
            user_id=uuid4(), email=identity.email, email_verified_at=self.clock(),
            first_name=command.first_name or identity.first_name,
            last_name=command.last_name or identity.last_name,
            status=AccountStatus.ACTIVE,
        )
        self.accounts.add(account)
        self.accounts.add_identity(AuthIdentity(
            user_id=account.user_id, provider=provider, provider_subject=identity.subject,
        ))
        try:
            self.accounts.flush()
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            if constraint in {"uq_user_account_email_present", "uq_auth_identity_provider_subject"}:
                raise SocialEmailConflict from exc
            raise
        return account

    def _require_market(self, command: SocialLoginCommand, operation: str) -> None:
        try:
            market = self.countries.resolve_country(command.country_code)
        except KeyError as exc:
            raise SocialMarketUnavailable from exc
        if not self.countries.is_operation_enabled(market.country_id, operation):
            raise SocialMarketUnavailable
        if operation == "REGISTER" and not self.countries.is_locale_enabled(
            market.country_id, command.locale_code,
        ):
            raise SocialMarketUnavailable


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
