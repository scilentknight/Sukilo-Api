"""Read country reference data and effective policies from PostgreSQL."""

from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.ports.country import AddressPolicy, CountryReference

_COUNTRY_COLUMNS = """country_id, code, name, default_locale_code,
    default_currency_code, timezone, phone_country_code, status, checkout_enabled"""
_ACTIVE_OPERATIONS = frozenset({
    "REGISTER", "LOGIN", "RESET", "RESET_PASSWORD", "CUSTOMER_PREFERENCE",
    "CUSTOMER_ADDRESS", "CUSTOMER_IDENTIFIER_CHANGE", "iam.assignment.manage",
    "SELLER_ONBOARDING",
})


@dataclass(frozen=True, slots=True)
class MarketLanguage:
    """Expose one selectable language and the locale to send to APIs."""

    language_code: str
    locale_code: str
    language_name: str
    native_name: str
    direction: str


@dataclass(frozen=True, slots=True)
class MarketCountry:
    """Expose active country selector metadata."""

    country_id: UUID
    code: str
    name: str
    default_locale_code: str
    default_currency_code: str
    timezone: str
    phone_country_code: str
    status: str
    checkout_enabled: bool
    languages: tuple[MarketLanguage, ...] = ()


@dataclass(frozen=True, slots=True)
class CountryPolicy:
    """Represent one effective country policy version."""

    country_policy_id: UUID
    version: int
    payload: dict[str, object]


class DatabaseCountryReader:
    """Read market state in the caller's existing transaction."""

    def __init__(self, db: Session) -> None:
        """Bind lookups to the request session."""
        self.db = db

    def list_active(self) -> list[MarketCountry]:
        """Return countries available to a public selector."""
        result = self.db.execute(text(
            f"SELECT {_COUNTRY_COLUMNS} FROM market.country WHERE status = 'ACTIVE' ORDER BY name"
        ))
        countries = [MarketCountry(**row) for row in result.mappings()]
        languages = self._selector_languages()
        return [
            replace(country, languages=tuple(languages.get(country.country_id, ())))
            for country in countries
        ]

    def _selector_languages(self) -> dict[UUID, list[MarketLanguage]]:
        rows = self.db.execute(text("""
            SELECT DISTINCT ON (country.country_id, locale.language_code <> 'en')
                country.country_id, locale.locale_code, locale.language_code,
                locale.language_name, locale.native_name, locale.direction
            FROM market.country AS country
            JOIN market.country_locale AS enabled USING (country_id)
            JOIN market.locale AS locale USING (locale_code)
            WHERE country.status = 'ACTIVE' AND enabled.is_enabled AND locale.status = 'ACTIVE'
            ORDER BY country.country_id, locale.language_code <> 'en',
                (locale.locale_code = locale.language_code || '-' || country.code) DESC,
                enabled.is_default DESC, enabled.sort_order, locale.locale_code
        """)).mappings()
        languages: dict[UUID, list[MarketLanguage]] = {}
        for row in rows:
            data = dict(row)
            country_id = data.pop("country_id")
            languages.setdefault(country_id, []).append(MarketLanguage(**data))
        return languages

    def resolve_country(self, code: str) -> CountryReference:
        """Resolve a registered ISO country code."""
        row = self.db.execute(text(
            "SELECT country_id, code, status FROM market.country WHERE code = :code"
        ), {"code": code.strip().upper()}).mappings().one_or_none()
        if row is None:
            raise KeyError("Country is unavailable.")
        return CountryReference(**row)

    def resolve_country_id(self, country_id: UUID) -> CountryReference:
        """Resolve a country ID without manufacturing unknown markets."""
        country = self._country(country_id)
        return CountryReference(country.country_id, country.code, country.status)

    def is_operation_enabled(self, country_id: UUID, operation: str) -> bool:
        """Require an active market and honor the checkout switch."""
        country = self._country(country_id)
        if country.status != "ACTIVE":
            return False
        if operation == "CHECKOUT":
            return country.checkout_enabled
        return operation in _ACTIVE_OPERATIONS

    def is_locale_enabled(self, country_id: UUID, locale_code: str) -> bool:
        """Return whether the locale is enabled and active for this country."""
        return bool(self.db.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM market.country_locale AS enabled
                JOIN market.locale USING (locale_code)
                WHERE enabled.country_id = :country_id AND enabled.locale_code = :code
                  AND enabled.is_enabled AND market.locale.status = 'ACTIVE'
            )
        """), {"country_id": country_id, "code": locale_code.strip()}))

    def is_currency_enabled(self, country_id: UUID, currency_code: str) -> bool:
        """Return whether an active currency has an enabled country role."""
        return bool(self.db.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM market.country_currency AS available
                JOIN market.currency USING (currency_code)
                WHERE available.country_id = :country_id AND available.currency_code = :code
                  AND available.enabled AND market.currency.status = 'ACTIVE'
            )
        """), {"country_id": country_id, "code": currency_code.strip().upper()}))

    def default_currency_code(self, country_id: UUID) -> str:
        """Return the default enabled settlement currency."""
        value = self.db.scalar(text("""
            SELECT currency_code FROM market.country_currency AS configured
            JOIN market.currency USING (currency_code)
            WHERE configured.country_id = :country_id AND configured.currency_role = 'SETTLEMENT'
              AND configured.is_default AND configured.enabled AND market.currency.status = 'ACTIVE'
        """), {"country_id": country_id})
        if value is None:
            raise KeyError("Settlement currency is unavailable.")
        return value

    def default_locale_code(self, country_id: UUID) -> str:
        """Return the configured default storefront locale."""
        return self._country(country_id).default_locale_code

    def geography_belongs_to_country(self, country_id: UUID, geography_area_id: UUID) -> bool:
        """Check that the geography exists and is active in the specified country."""
        return bool(self.db.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM market.geography_area
                WHERE country_id = :country_id AND geography_area_id = :area_id AND status = 'ACTIVE'
            )
        """), {"country_id": country_id, "area_id": geography_area_id}))

    def get_address_policy(self, country_id: UUID) -> AddressPolicy:
        """Return country address rules or baseline optional address fields."""
        policy = self.get_active_policy(country_id, "ADDRESS")
        payload = policy.payload if policy else {}
        return AddressPolicy(
            postal_code_required=payload.get("postal_code_required") is True,
            geography_required=payload.get("geography_required") is True,
            coordinates_allowed=payload.get("coordinates_allowed", True) is True,
        )

    def get_active_policy_version(self, country_id: UUID, consent_type: str) -> str:
        """Return the effective external version supplied to the client."""
        policy = self.get_active_policy(country_id, consent_type)
        if policy is None:
            raise KeyError("Country policy version is unavailable.")
        return str(policy.payload.get("external_version", policy.version))

    def get_active_policy(
        self, country_id: UUID, policy_type: str, *, at: datetime | None = None,
    ) -> CountryPolicy | None:
        """Find the latest active policy whose effective period contains the given time."""
        row = self.db.execute(text("""
            SELECT country_policy_id, version, payload FROM market.country_policy
            WHERE country_id = :country_id AND policy_type = :policy_type AND status = 'ACTIVE'
              AND effective_from <= coalesce(CAST(:at AS timestamptz), statement_timestamp())
              AND (effective_to IS NULL
                   OR effective_to > coalesce(CAST(:at AS timestamptz), statement_timestamp()))
            ORDER BY effective_from DESC, version DESC LIMIT 1
        """), {"country_id": country_id, "policy_type": policy_type, "at": at})
        policy = row.mappings().one_or_none()
        return CountryPolicy(**policy) if policy is not None else None

    def _country(self, country_id: UUID) -> MarketCountry:
        row = self.db.execute(text(
            f"SELECT {_COUNTRY_COLUMNS} FROM market.country WHERE country_id = :country_id"
        ), {"country_id": country_id}).mappings().one_or_none()
        if row is None:
            raise KeyError("Country is unavailable.")
        return MarketCountry(**row)
