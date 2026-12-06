"""Resolve the current seller checklist and validate submission evidence."""

from collections.abc import Callable, Iterable
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.modules.market.repository import CountryPolicy
from app.modules.vendor.errors import VendorServiceError
from app.modules.vendor.models import VendorCountry, VendorDocument
from app.modules.vendor.types import DocumentType, OwnerIdKind, VendorType, VerificationStatus
from app.ports.country import CountryReader


class BusinessField(StrEnum):
    """List private application fields that a policy may require."""

    REGISTRATION = "business_registration_no"
    TAX = "tax_registration_no"
    VAT = "vat_registration_no"
    ADDRESS = "business_address"
    LICENSING_JURISDICTION = "licensing_jurisdiction"
    LICENSING_AUTHORITY = "licensing_authority"
    VAT_REGISTERED = "vat_registered"


class VatRegistrationRule(BaseModel):
    """Describe the registration number and certificate needed for VAT sellers."""

    model_config = ConfigDict(extra="forbid")

    number_field: BusinessField = BusinessField.VAT
    number_digits: int = Field(ge=1, le=120)
    document_type: DocumentType
    document_label: str


class EvidenceRequirements(BaseModel):
    """Describe the configured evidence required for one entity type."""

    model_config = ConfigDict(extra="forbid")

    source: str = "BASELINE"
    fields: dict[BusinessField, str] = Field(default_factory=dict)
    documents: dict[DocumentType, str]
    owner_id_kinds: tuple[OwnerIdKind, ...] = ()
    document_expiry_required: tuple[DocumentType, ...] = ()
    vat_registration: VatRegistrationRule | None = None
    recheck_on_approval: bool = False
    notes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def check_rules(self) -> "EvidenceRequirements":
        """Reject contradictory field and document rules."""
        if self.vat_registration is not None and (
            self.vat_registration.number_field != BusinessField.VAT
            or BusinessField.VAT in self.fields
            or BusinessField.VAT_REGISTERED not in self.fields
            or self.vat_registration.document_type in self.documents
        ):
            raise ValueError("Invalid conditional VAT requirements.")
        return self


class SellerPolicyPayload(BaseModel):
    """Validate the versioned country policy payload before use."""

    model_config = ConfigDict(extra="forbid")

    entity_types: dict[VendorType, EvidenceRequirements]


class SellerChecklist(BaseModel):
    """Expose the current checklist without private application values."""

    country_code: str
    vendor_type: VendorType
    policy_version: int | None
    terms_version: str
    requirements: EvidenceRequirements


class PolicyReader(Protocol):
    """Read versioned onboarding configuration."""

    def get_active_policy(
        self, country_id: UUID, policy_type: str, *, at: datetime | None = None,
    ) -> CountryPolicy | None:
        """Return the matching effective policy."""
        ...


class SellerPolicyService:
    """Resolve and enforce effective onboarding rules."""

    def __init__(
        self, countries: CountryReader, policies: PolicyReader, clock: Callable[[], datetime],
    ) -> None:
        """Initialize country references, policy persistence, and time."""
        self.countries = countries
        self.policies = policies
        self.clock = clock

    def get_checklist(self, country_code: str, vendor_type: VendorType) -> SellerChecklist:
        """Return only the rules for the requested active market and entity."""
        try:
            country = self.countries.resolve_country(country_code)
        except KeyError as exc:
            raise VendorServiceError(404, "Country is unavailable.") from exc
        if not self.countries.is_operation_enabled(country.country_id, "SELLER_ONBOARDING"):
            raise VendorServiceError(403, "Seller onboarding is not enabled.")
        return self.for_application(country.country_id, vendor_type)

    def for_application(self, country_id: UUID, vendor_type: VendorType) -> SellerChecklist:
        """Bind seller evidence and terms to the same effective time."""
        now = self.clock()
        policy = self.policies.get_active_policy(country_id, "SELLER_ONBOARDING", at=now)
        terms = self.policies.get_active_policy(country_id, "SELLER_TERMS", at=now)
        if policy is None or terms is None:
            raise VendorServiceError(503, "Seller onboarding policy is unavailable.")
        try:
            requirements = SellerPolicyPayload.model_validate(policy.payload).entity_types[vendor_type]
            country = self.countries.resolve_country_id(country_id)
        except (ValidationError, KeyError) as exc:
            raise VendorServiceError(503, "Seller onboarding policy is unavailable.") from exc
        return SellerChecklist(
            country_code=country.code,
            vendor_type=vendor_type,
            policy_version=policy.version,
            terms_version=str(terms.payload.get("external_version", terms.version)),
            requirements=requirements,
        )


def validate_evidence(
    requirements: EvidenceRequirements,
    country: VendorCountry,
    documents: Iterable[VendorDocument],
    now: datetime,
) -> None:
    """Reject missing fields, rejected files, and expired or invalid ID documents."""
    validate_vat_declaration(
        requirements.vat_registration, country.vat_registered, country.vat_registration_no,
    )
    present = {
        document.document_type
        for document in documents
        if document.verification_status != VerificationStatus.REJECTED
        and (document.expires_at is None or document.expires_at > now)
        and (document.expires_at is not None
             or document.document_type not in requirements.document_expiry_required)
        and (
            document.document_type != DocumentType.OWNER_ID
            or not requirements.owner_id_kinds
            or document.owner_id_kind in requirements.owner_id_kinds
        )
    }
    missing = [
        field.value for field in requirements.fields
        if _is_missing(getattr(country, field.value))
    ]
    missing.extend(kind.value for kind in requirements.documents if kind not in present)
    vat = requirements.vat_registration
    if vat is not None and country.vat_registered is True:
        if not country.vat_registration_no:
            missing.append(vat.number_field.value)
        if vat.document_type not in present:
            missing.append(vat.document_type.value)
    if missing:
        raise VendorServiceError(
            422, f"Missing required seller evidence: {', '.join(missing)}.",
            code="VENDOR_EVIDENCE_INCOMPLETE",
        )


def validate_vat_declaration(
    rule: VatRegistrationRule | None, registered: bool | None, number: str | None,
) -> None:
    """Validate a declared VAT number without making a tax liability decision."""
    if rule is None or number is None:
        return
    if registered is False:
        raise VendorServiceError(
            422, "Omit vat_registration_no when vat_registered is false.",
            code="VENDOR_VAT_DECLARATION_INVALID",
        )
    if len(number) != rule.number_digits or not number.isascii() or not number.isdecimal():
        raise VendorServiceError(
            422, f"vat_registration_no must contain exactly {rule.number_digits} digits.",
            code="VENDOR_VAT_NUMBER_INVALID",
        )


def _is_missing(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())
