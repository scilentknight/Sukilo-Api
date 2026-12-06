"""Verify customer ID tokens issued by Google or Apple."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import jwt

from app.core.identifiers import IdentifierValidationError, normalize_email


class SocialProvider(StrEnum):
    """Select a supported customer sign-in provider."""

    GOOGLE = "google"
    APPLE = "apple"


class SocialTokenInvalid(Exception):
    """Report a provider token that does not authenticate the request."""


class SocialProviderUnavailable(Exception):
    """Report a disabled provider or unavailable signing-key service."""


@dataclass(frozen=True, slots=True)
class SocialIdentity:
    """Carry the checked subject and profile claims from an ID token."""

    subject: str
    nonce: str
    email: str | None
    first_name: str | None = None
    last_name: str | None = None


_TRUST = {
    SocialProvider.GOOGLE: (
        ("https://accounts.google.com", "accounts.google.com"),
        "https://www.googleapis.com/oauth2/v3/certs",
    ),
    SocialProvider.APPLE: (
        ("https://appleid.apple.com",),
        "https://appleid.apple.com/auth/keys",
    ),
}


class SocialTokenVerifier:
    """Validate ID tokens with fixed provider issuers, keys, and audiences."""

    def __init__(self, *, google_client_id: str | None, apple_client_id: str | None) -> None:
        """Configure the web clients enabled in this deployment."""
        self._client_ids = {
            SocialProvider.GOOGLE: (google_client_id or "").strip(),
            SocialProvider.APPLE: (apple_client_id or "").strip(),
        }
        self._keys = {
            provider: jwt.PyJWKClient(_TRUST[provider][1], timeout=4, lifespan=300)
            for provider, client_id in self._client_ids.items()
            if client_id
        }

    def client_id(self, provider: SocialProvider) -> str:
        """Return the configured public client ID or reject a disabled provider."""
        client_id = self._client_ids.get(provider)
        if not client_id:
            raise SocialProviderUnavailable("This sign-in provider is not configured.")
        return client_id

    def verify(self, provider: SocialProvider, token: str) -> SocialIdentity:
        """Decode a signed ID token and return only the claims used by Sukilo."""
        audience = self.client_id(provider)
        try:
            header = jwt.get_unverified_header(token)
            key_id = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(key_id, str) or not key_id:
                raise SocialTokenInvalid
            key = self._keys[provider].get_signing_key(key_id)
            claims = jwt.decode(
                token, key.key, algorithms=["RS256"], audience=audience,
                issuer=_TRUST[provider][0],
                options={
                    "require": ["iss", "aud", "exp", "iat", "sub", "nonce"],
                    "strict_aud": True,
                },
            )
        except jwt.PyJWKClientConnectionError as exc:
            raise SocialProviderUnavailable("Could not verify the provider token. Try again.") from exc
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError) as exc:
            raise SocialTokenInvalid from exc
        return _parse_identity(provider, audience, claims)


def _parse_identity(
    provider: SocialProvider, audience: str, claims: dict[str, Any],
) -> SocialIdentity:
    subject, nonce = claims["sub"], claims["nonce"]
    if (
        not isinstance(subject, str) or not 1 <= len(subject) <= 255
        or not subject.isascii() or not subject.isprintable()
        or not isinstance(nonce, str) or not 1 <= len(nonce) <= 512
        or claims.get("azp", audience) != audience
    ):
        raise SocialTokenInvalid
    return SocialIdentity(
        subject=subject, nonce=nonce, email=_verified_email(provider, claims),
        first_name=_name(claims.get("given_name")), last_name=_name(claims.get("family_name")),
    )


def _verified_email(provider: SocialProvider, claims: dict[str, Any]) -> str | None:
    email = claims.get("email")
    verified = claims.get("email_verified")
    if not isinstance(email, str):
        return None
    if verified is not True and not (provider is SocialProvider.APPLE and verified == "true"):
        return None
    try:
        normalized = normalize_email(email)
    except IdentifierValidationError:
        return None
    if provider is SocialProvider.GOOGLE and not normalized.endswith("@gmail.com"):
        domain = claims.get("hd")
        if not isinstance(domain, str) or not domain:
            return None
    return normalized


def _name(value: Any) -> str | None:
    if not isinstance(value, str) or not value.isprintable():
        return None
    return value.strip()[:100] or None
