"""Save and submit one seller country application."""

import base64
import binascii
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.core.auth_context import AuthContext
from app.modules.access.vendor_grants import VendorAuthorizer
from app.modules.identity.types import AccountStatus, AuthPortal
from app.modules.vendor.errors import VendorServiceError
from app.modules.vendor.models import Vendor, VendorCountry, VendorDocument
from app.modules.vendor.onboarding_policy import (
    EvidenceRequirements,
    SellerPolicyService,
    validate_evidence,
    validate_vat_declaration,
)
from app.modules.vendor.repository import VendorRepository
from app.modules.vendor.service import VendorFoundationService
from app.modules.vendor.types import (
    DocumentType,
    LicensingJurisdiction,
    OnboardingStatus,
    OwnerIdKind,
    VendorStatus,
    VendorType,
    VerificationStatus,
)
from app.ports.country import CountryReader, CountryReference
from app.ports.document_storage import DocumentStorage

_MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
_EDITABLE = frozenset({OnboardingStatus.DRAFT, OnboardingStatus.REVIEW})
_BASELINE_DOCUMENT = {
    VendorType.COMPANY: DocumentType.REGISTRATION,
    VendorType.INDIVIDUAL: DocumentType.OWNER_ID,
    VendorType.SOLE_TRADER: DocumentType.REGISTRATION,
}


@dataclass(frozen=True, slots=True)
class DocumentView:
    """Expose document metadata without the storage key or number."""

    vendor_document_id: UUID
    document_type: DocumentType
    verification_status: VerificationStatus
    owner_id_kind: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BusinessDetailsView:
    """Expose the owning applicant's or reviewer's private business details."""

    version: int
    business_registration_no: str | None
    tax_registration_no: str | None
    vat_registration_no: str | None
    business_address: str | None
    licensing_jurisdiction: str | None = None
    licensing_authority: str | None = None
    vat_registered: bool | None = None


@dataclass(frozen=True, slots=True)
class ApplicationView:
    """Expose one seller country application."""

    vendor_id: UUID
    vendor_country_id: UUID
    country_id: UUID
    legal_name: str
    display_name: str
    vendor_type: VendorType
    vendor_status: VendorStatus
    onboarding_status: OnboardingStatus
    selling_enabled: bool
    payout_enabled: bool
    version: int
    documents: tuple[DocumentView, ...]
    country_code: str | None = None
    onboarding_policy_version: int | None = None


class AccountReader(Protocol):
    """Describe account lookups required by seller applications."""

    def get_by_id(self, user_id: UUID, *, for_update: bool = False) -> object:
        """Return one account."""
        ...

    def get_by_email(self, email: str, *, portal: AuthPortal = AuthPortal.CUSTOMER) -> object:
        """Return one account by normalized email."""
        ...


class VendorApplicationService:
    """Create, update, and submit seller country applications."""

    def __init__(
        self,
        repository: VendorRepository,
        accounts: AccountReader,
        countries: CountryReader,
        storage: DocumentStorage,
        authorizer: VendorAuthorizer,
        clock: Callable[[], datetime],
        *,
        policies: SellerPolicyService | None = None,
    ) -> None:
        """Initialize application dependencies."""
        self.repository = repository
        self.accounts = accounts
        self.countries = countries
        self.storage = storage
        self.authorizer = authorizer
        self.clock = clock
        self.policies = policies
        self.foundation = VendorFoundationService(repository)

    def create_draft(
        self,
        actor: AuthContext,
        *,
        country_code: str,
        legal_name: str,
        display_name: str,
        vendor_type: VendorType,
        vendor_id: UUID | None,
    ) -> ApplicationView:
        """Create a draft organization or another draft country."""
        self._require_active(actor.user_id)
        country = self._market(country_code)
        if vendor_id is None:
            row = self.foundation.create_draft_organization(
                created_by_user_id=actor.user_id,
                legal_name=legal_name,
                display_name=display_name,
                vendor_type=vendor_type,
                registration_country_id=country.country_id,
                market_country_id=country.country_id,
            )
            return self._view(self._owned_vendor(actor, row.vendor_id), row)
        vendor = self._owned_vendor(actor, vendor_id)
        if self.repository.get_country_for_market(vendor.vendor_id, country.country_id):
            raise VendorServiceError(409, "A country application already exists.")
        row = VendorCountry(
            vendor_id=vendor.vendor_id,
            country_id=country.country_id,
            onboarding_status=OnboardingStatus.DRAFT,
            verification_status=VerificationStatus.PENDING,
            selling_enabled=False,
            payout_enabled=False,
            version=1,
        )
        self.repository.add_country(row)
        return self._view(vendor, row)

    def update_draft(
        self,
        actor: AuthContext,
        vendor_country_id: UUID,
        *,
        expected_version: int,
        legal_name: str | None,
        display_name: str | None,
        vendor_type: VendorType | None,
    ) -> ApplicationView:
        """Update a draft or review application when the version matches."""
        country = self._editable_country(actor, vendor_country_id, expected_version)
        vendor = self._owned_vendor(actor, country.vendor_id)
        if legal_name is not None:
            vendor.legal_name = legal_name
        if display_name is not None:
            vendor.display_name = display_name
        if vendor_type is not None:
            vendor.vendor_type = vendor_type
        country.version += 1
        return self._view(vendor, country)

    def add_document(
        self,
        actor: AuthContext,
        vendor_country_id: UUID,
        *,
        document_type: DocumentType,
        document_number: str | None,
        content_base64: str,
        media_type: str,
        owner_id_kind: OwnerIdKind | None = None,
        expires_at: datetime | None = None,
    ) -> DocumentView:
        """Store private document bytes and keep only the opaque key."""
        country = self._editable_country(actor, vendor_country_id, None)
        self._validate_document_metadata(country, document_type, owner_id_kind, expires_at)
        content = _decode_content(content_base64)
        if not media_type.strip():
            raise VendorServiceError(422, "Document media type is required.")
        key = self.storage.put_private(content, media_type)
        document = VendorDocument(
            vendor_country_id=country.vendor_country_id,
            document_type=document_type,
            document_number=_masked_document_number(document_number),
            storage_key=key,
            verification_status=VerificationStatus.PENDING,
            owner_id_kind=owner_id_kind.value if owner_id_kind else None,
            expires_at=expires_at,
        )
        self.repository.add_document(document)
        self.repository.flush()
        return _document_view(document)

    def _validate_document_metadata(
        self,
        country: VendorCountry,
        kind: DocumentType,
        owner_id_kind: OwnerIdKind | None,
        expires_at: datetime | None,
    ) -> None:
        if expires_at is not None and (
            expires_at.utcoffset() is None or expires_at <= self.clock()
        ):
            raise VendorServiceError(422, "Document expiry must be a future timestamp with a timezone.")
        if owner_id_kind is not None and kind != DocumentType.OWNER_ID:
            raise VendorServiceError(422, "Owner ID kind applies only to OWNER_ID documents.")
        policy = self._requirements(country)
        if policy is None:
            return
        if kind in policy.document_expiry_required and expires_at is None:
            raise VendorServiceError(422, "expires_at is required for this document type.")
        if (
            kind == DocumentType.OWNER_ID
            and policy.owner_id_kinds
            and owner_id_kind not in policy.owner_id_kinds
        ):
            allowed = ", ".join(policy.owner_id_kinds)
            raise VendorServiceError(422, f"owner_id_kind must be one of: {allowed}.")

    def _requirements(self, country: VendorCountry) -> EvidenceRequirements | None:
        if self.policies is None:
            return None
        vendor = self.repository.get_vendor(country.vendor_id)
        if vendor is None:
            raise VendorServiceError(404, "Application is unavailable.")
        return self.policies.for_application(country.country_id, vendor.vendor_type).requirements

    def submit(
        self,
        actor: AuthContext,
        vendor_country_id: UUID,
        *,
        terms_version: str,
        policy_version: int | None = None,
    ) -> ApplicationView:
        """Move a complete draft or review application to submitted."""
        self._require_active(actor.user_id)
        country = self._lock_country(vendor_country_id)
        vendor = self._owned_vendor(actor, country.vendor_id)
        if country.onboarding_status not in _EDITABLE:
            raise VendorServiceError(409, "Application cannot be submitted.")
        self._require_onboarding(country.country_id)
        if self.policies is None:
            active_terms = self.countries.get_active_policy_version(country.country_id, "SELLER_TERMS")
            requirements = EvidenceRequirements(
                documents={_BASELINE_DOCUMENT[vendor.vendor_type]: "Required evidence"},
            )
            current_version = None
        else:
            checklist = self.policies.for_application(country.country_id, vendor.vendor_type)
            active_terms, current_version = checklist.terms_version, checklist.policy_version
            requirements = checklist.requirements
        if policy_version is not None and policy_version != current_version:
            raise VendorServiceError(409, "Seller checklist changed. Reload the current checklist.")
        if terms_version != active_terms:
            raise VendorServiceError(422, "Seller terms version is not active.")
        now = self.clock()
        validate_evidence(
            requirements, country,
            self.repository.list_documents(country.vendor_country_id), now,
        )
        country.onboarding_policy_version = current_version
        country.terms_version = terms_version
        country.terms_accepted_at = now
        country.onboarding_status = OnboardingStatus.SUBMITTED
        country.selling_enabled = False
        country.payout_enabled = False
        country.version += 1
        return self._view(vendor, country)

    def list_own_applications(self, actor: AuthContext) -> list[ApplicationView]:
        """Return all seller country applications owned by or employing the actor."""
        views: list[ApplicationView] = []
        for vendor in self.repository.list_vendors_for_user(actor.user_id):
            for country in self.repository.list_countries_for_vendor(vendor.vendor_id):
                views.append(self._view(vendor, country))
        return views

    def get_application(
        self,
        actor: AuthContext,
        vendor_country_id: UUID,
    ) -> ApplicationView:
        """Return an application to its applicant or a same-country reviewer."""
        vendor, country = self._visible_application(actor, vendor_country_id)
        return self._view(vendor, country)

    def get_business_details(
        self, actor: AuthContext, vendor_country_id: UUID,
    ) -> BusinessDetailsView:
        """Return private details only when the caller can see the application."""
        _, country = self._visible_application(actor, vendor_country_id)
        return _business_details(country)

    def save_business_details(
        self,
        actor: AuthContext,
        vendor_country_id: UUID,
        *,
        expected_version: int,
        business_registration_no: str | None,
        tax_registration_no: str | None,
        vat_registration_no: str | None,
        business_address: str | None,
        licensing_jurisdiction: LicensingJurisdiction | None = None,
        licensing_authority: str | None = None,
        vat_registered: bool | None = None,
    ) -> BusinessDetailsView:
        """Replace one editable application’s private details."""
        country = self._editable_country(actor, vendor_country_id, expected_version)
        policy = self._requirements(country)
        vat_number = _optional_text(vat_registration_no)
        validate_vat_declaration(
            policy.vat_registration if policy else None, vat_registered, vat_number,
        )
        country.business_registration_no = _optional_text(business_registration_no)
        country.tax_registration_no = _optional_text(tax_registration_no)
        country.vat_registration_no = vat_number
        country.business_address = _optional_text(business_address)
        country.licensing_jurisdiction = licensing_jurisdiction.value if licensing_jurisdiction else None
        country.licensing_authority = _optional_text(licensing_authority)
        country.vat_registered = vat_registered
        country.version += 1
        return _business_details(country)

    def _visible_application(
        self, actor: AuthContext, vendor_country_id: UUID,
    ) -> tuple[Vendor, VendorCountry]:
        country = self.repository.get_country(vendor_country_id)
        if country is None:
            raise VendorServiceError(404, "Application is unavailable.")
        vendor = self.repository.get_vendor(country.vendor_id)
        if vendor is None:
            raise VendorServiceError(404, "Application is unavailable.")
        if vendor.created_by_user_id == actor.user_id:
            return vendor, country
        if self.authorizer.allows(
            actor,
            "vendor.application.review",
            country.country_id,
            country.vendor_id,
        ):
            return vendor, country
        raise VendorServiceError(404, "Application is unavailable.")

    def get_document(
        self,
        actor: AuthContext,
        vendor_country_id: UUID,
        vendor_document_id: UUID,
    ) -> DocumentView:
        """Return document metadata when the caller can see the application."""
        return _document_view(self._visible_document(actor, vendor_country_id, vendor_document_id))

    def download_document(
        self, actor: AuthContext, vendor_country_id: UUID, vendor_document_id: UUID,
    ) -> bytes:
        """Return private bytes only to the same applicant or a country reviewer."""
        document = self._visible_document(actor, vendor_country_id, vendor_document_id)
        try:
            return self.storage.open_private(document.storage_key)
        except KeyError as exc:
            raise VendorServiceError(404, "Document file is unavailable.") from exc

    def _visible_document(
        self, actor: AuthContext, vendor_country_id: UUID, vendor_document_id: UUID,
    ) -> VendorDocument:
        self._visible_application(actor, vendor_country_id)
        document = self.repository.get_document(vendor_document_id)
        if document is None or document.vendor_country_id != vendor_country_id:
            raise VendorServiceError(404, "Document is unavailable.")
        return document

    def _editable_country(
        self,
        actor: AuthContext,
        vendor_country_id: UUID,
        expected_version: int | None,
    ) -> VendorCountry:
        """Lock a draft or review row owned by the actor."""
        country = self._lock_country(vendor_country_id)
        self._owned_vendor(actor, country.vendor_id)
        if country.onboarding_status not in _EDITABLE:
            raise VendorServiceError(409, "Application cannot be edited.")
        if expected_version is not None and country.version != expected_version:
            raise VendorServiceError(409, "Application version is stale.")
        return country

    def _lock_country(self, vendor_country_id: UUID) -> VendorCountry:
        """Lock one country application or hide a missing row."""
        country = self.repository.get_country(vendor_country_id, for_update=True)
        if country is None:
            raise VendorServiceError(404, "Application is unavailable.")
        return country

    def _owned_vendor(self, actor: AuthContext, vendor_id: UUID) -> Vendor:
        """Return the actor's organization or hide another seller's row."""
        vendor = self.repository.get_vendor(vendor_id, for_update=True)
        if vendor is None or vendor.created_by_user_id != actor.user_id:
            raise VendorServiceError(404, "Application is unavailable.")
        return vendor

    def _require_active(self, user_id: UUID) -> None:
        """Require a registered seller before an application mutation."""
        account = self.accounts.get_by_id(user_id, for_update=True)
        status = getattr(account, "status", None)
        if status != AccountStatus.ACTIVE or getattr(account, "portal", None) != AuthPortal.VENDOR:
            raise VendorServiceError(
                403, "Register and sign in with a seller account to apply.",
                code="VENDOR_ACCOUNT_REQUIRED",
            )

    def _market(self, country_code: str) -> CountryReference:
        """Resolve a market and require seller onboarding."""
        try:
            country = self.countries.resolve_country(country_code)
        except (KeyError, ValueError, UnicodeError) as exc:
            raise VendorServiceError(422, "Country is unavailable.") from exc
        self._require_onboarding(country.country_id)
        return country

    def _require_onboarding(self, country_id: UUID) -> None:
        """Reject a market that does not accept seller applications."""
        if not self.countries.is_operation_enabled(country_id, "SELLER_ONBOARDING"):
            raise VendorServiceError(403, "Seller onboarding is not enabled.")

    def _view(self, vendor: Vendor, country: VendorCountry) -> ApplicationView:
        """Build a response that omits storage keys and document numbers."""
        documents = tuple(
            _document_view(document)
            for document in self.repository.list_documents(country.vendor_country_id)
        )
        country_code: str | None = None
        try:
            country_code = self.countries.resolve_country_id(country.country_id).code
        except (KeyError, ValueError, UnicodeError):
            country_code = None
        return ApplicationView(
            vendor_id=vendor.vendor_id,
            vendor_country_id=country.vendor_country_id,
            country_id=country.country_id,
            country_code=country_code,
            legal_name=vendor.legal_name,
            display_name=vendor.display_name,
            vendor_type=vendor.vendor_type,
            vendor_status=vendor.status,
            onboarding_status=country.onboarding_status,
            selling_enabled=country.selling_enabled,
            payout_enabled=country.payout_enabled,
            version=country.version,
            documents=documents,
            onboarding_policy_version=country.onboarding_policy_version,
        )


def _document_view(document: VendorDocument) -> DocumentView:
    """Copy public document fields and drop the storage key."""
    return DocumentView(
        document.vendor_document_id,
        document.document_type,
        document.verification_status,
        document.owner_id_kind,
        document.expires_at,
    )


def _decode_content(content_base64: str) -> bytes:
    """Decode a bounded document payload."""
    if len(content_base64) > ((_MAX_DOCUMENT_BYTES + 2) // 3) * 4:
        raise VendorServiceError(422, "Document content is invalid.")
    try:
        content = base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VendorServiceError(422, "Document content is invalid.") from exc
    if not content or len(content) > _MAX_DOCUMENT_BYTES:
        raise VendorServiceError(422, "Document content is invalid.")
    return content


def _business_details(country: VendorCountry) -> BusinessDetailsView:
    return BusinessDetailsView(
        version=country.version,
        business_registration_no=country.business_registration_no,
        tax_registration_no=country.tax_registration_no,
        vat_registration_no=country.vat_registration_no,
        business_address=country.business_address,
        licensing_jurisdiction=country.licensing_jurisdiction,
        licensing_authority=country.licensing_authority,
        vat_registered=country.vat_registered,
    )


def _optional_text(value: str | None) -> str | None:
    return (value.strip() or None) if value else None


def _masked_document_number(value: str | None) -> str | None:
    cleaned = _optional_text(value)
    if cleaned is None:
        return None
    return f"****{cleaned[-4:]}" if len(cleaned) > 4 else "****"
