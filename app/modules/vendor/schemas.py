"""Describe seller application HTTP payloads."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, StrictBool, StringConstraints

from app.modules.vendor.types import (
    AccountType,
    DocumentType,
    LicensingJurisdiction,
    OnboardingStatus,
    OwnerIdKind,
    StorefrontStatus,
    VendorStatus,
    VendorStaffRole,
    VendorType,
    VerificationStatus,
)

NonBlankText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00-\x1f\x7f]+$")
]
CountryCode = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{2}$")
]
MediaType = Annotated[
    str, StringConstraints(
        strip_whitespace=True, max_length=120, pattern=r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$",
    ),
]


class ApplicationCreateRequest(BaseModel):
    """Describe a new draft seller application."""

    model_config = ConfigDict(json_schema_extra={"example": {
        "country_code": "NP", "legal_name": "Demo Trading Pvt. Ltd.",
        "display_name": "Demo Trading", "vendor_type": "COMPANY",
    }})

    country_code: CountryCode = Field(description="Copy `code` from GET /api/v1/market/countries.")
    legal_name: NonBlankText = Field(max_length=200)
    display_name: NonBlankText = Field(max_length=160)
    vendor_type: VendorType
    vendor_id: UUID | None = Field(
        default=None, description="Omit for a new organization; use its vendor_id for another country.",
    )


class ApplicationUpdateRequest(BaseModel):
    """Describe an optimistic application edit."""

    expected_version: int = Field(ge=1, description="Copy the application’s latest `version`.")
    legal_name: Annotated[NonBlankText, Field(max_length=200)] | None = None
    display_name: Annotated[NonBlankText, Field(max_length=160)] | None = None
    vendor_type: VendorType | None = None


class DocumentUploadMetadata(BaseModel):
    """Describe the metadata fields sent alongside a seller document."""

    document_type: DocumentType = Field(description="Use a document type from the country checklist.")
    document_number: Annotated[NonBlankText, Field(max_length=80)] | None = None
    owner_id_kind: OwnerIdKind | None = None
    expires_at: AwareDatetime | None = Field(
        default=None, description="Future ISO timestamp with an offset for documents that require expiry.",
    )


class BusinessDetailsUpdateRequest(BaseModel):
    """Replace the country-scoped private evidence fields on a draft."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"example": {
        "expected_version": 1, "business_registration_no": "DEMO-AE-123",
        "business_address": "Example office, Dubai, UAE",
        "licensing_jurisdiction": "MAINLAND",
        "licensing_authority": "Dubai Department of Economy and Tourism", "vat_registered": False,
    }})

    expected_version: int = Field(ge=1)
    business_registration_no: Annotated[NonBlankText, Field(max_length=80)] | None = None
    tax_registration_no: Annotated[NonBlankText, Field(max_length=80)] | None = None
    vat_registration_no: Annotated[NonBlankText, Field(max_length=120)] | None = None
    business_address: Annotated[NonBlankText, Field(max_length=500)] | None = None
    licensing_jurisdiction: LicensingJurisdiction | None = None
    licensing_authority: Annotated[NonBlankText, Field(max_length=160)] | None = None
    vat_registered: StrictBool | None = None


class BusinessDetailsResponse(BaseModel):
    """Return private details to the owning applicant or country reviewer."""

    version: int
    business_registration_no: str | None
    tax_registration_no: str | None
    vat_registration_no: str | None
    business_address: str | None
    licensing_jurisdiction: LicensingJurisdiction | None = None
    licensing_authority: str | None = None
    vat_registered: bool | None = None


class SubmitApplicationRequest(BaseModel):
    """Describe seller terms accepted at submit time."""

    model_config = ConfigDict(json_schema_extra={"example": {
        "terms_version": "dev-1", "policy_version": 1,
    }})

    terms_version: NonBlankText = Field(max_length=64, description="Copy `terms_version` from the country checklist.")
    policy_version: int | None = Field(
        default=None, ge=1, description="Copy `policy_version` from the same checklist. Reload it on 409.",
    )


class DocumentResponse(BaseModel):
    """Expose document metadata without a storage key."""

    vendor_document_id: UUID
    document_type: DocumentType
    verification_status: VerificationStatus
    owner_id_kind: OwnerIdKind | None = None
    expires_at: datetime | None = None


class ApplicationResponse(BaseModel):
    """Expose one seller country application."""

    vendor_id: UUID = Field(description="Organization ID; reuse when applying in another country.")
    vendor_country_id: UUID = Field(description="Application ID for business details, documents, and submission.")
    country_id: UUID
    country_code: str | None = None
    legal_name: str
    display_name: str
    vendor_type: VendorType
    vendor_status: VendorStatus
    onboarding_status: OnboardingStatus
    selling_enabled: bool
    payout_enabled: bool
    version: int
    documents: list[DocumentResponse]
    onboarding_policy_version: int | None = None
    review_reason: str | None = Field(default=None, description="Latest reason for rejection or requested corrections.")


class ReviewReasonRequest(BaseModel):
    """Describe a rejection or information request."""

    reason: str = Field(min_length=1, max_length=500)


class InvitationCreateRequest(BaseModel):
    """Describe a staff invitation."""

    vendor_id: UUID
    country_code: str = Field(min_length=2, max_length=2)
    email: EmailStr
    role_code: VendorStaffRole = Field(description="Vendor staff role applied only after owner approval.")


class InvitationResponse(BaseModel):
    """Return a new invitation token once."""

    invitation_id: UUID
    expires_at: datetime
    token: str


class VendorStaffApplicationResponse(BaseModel):
    """Return a vendor staff application without including private file keys."""

    invitation_id: UUID
    vendor_id: UUID
    country_id: UUID
    email: EmailStr
    staff_role_code: VendorStaffRole
    review_status: str
    review_reason: str | None
    submission_revision: int
    has_evidence: bool


class VendorStaffReviewRequest(BaseModel):
    """Record the owner's decision on a submitted application."""

    decision: Literal["APPROVED", "CORRECTIONS_REQUIRED", "REJECTED"]
    submission_revision: int = Field(ge=1, description="Submitted revision reviewed by the owner.")
    reason: str | None = Field(default=None, min_length=1, max_length=500)


class ChangeVendorStaffRoleRequest(BaseModel):
    """Replace the role of approved staff in the original vendor and country."""

    role_code: VendorStaffRole
    reason: str = Field(min_length=1, max_length=255)


class InvitationAcceptRequest(BaseModel):
    """Carry the one-time invitation token."""

    token: str = Field(min_length=20, max_length=512)


class MemberRevokeRequest(BaseModel):
    """Describe a staff revocation in one country."""

    country_code: str = Field(min_length=2, max_length=2)
    reason: str = Field(min_length=1, max_length=255)


class StoreUpsertRequest(BaseModel):
    """Describe one storefront and one translation."""

    model_config = ConfigDict(extra="forbid")

    vendor_id: UUID
    country_code: str = Field(min_length=2, max_length=2)
    slug: str = Field(min_length=1, max_length=160)
    locale_code: str = Field(min_length=2, max_length=16)
    name: str = Field(min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=4000)
    seo_title: str | None = Field(default=None, max_length=160)
    seo_description: str | None = Field(default=None, max_length=320)


class StoreCountryRequest(BaseModel):
    """Identify the store to activate."""

    model_config = ConfigDict(extra="forbid")

    vendor_id: UUID
    country_code: str = Field(min_length=2, max_length=2)


class StoreResponse(BaseModel):
    """Expose store copy and selling flags."""

    store_id: UUID
    vendor_id: UUID
    country_id: UUID
    slug: str
    status: StorefrontStatus
    locale_code: str
    name: str
    selling_enabled: bool
    payout_enabled: bool


class PayoutAccountRequest(BaseModel):
    """Describe a new payout destination."""

    model_config = ConfigDict(extra="forbid")

    vendor_id: UUID
    country_code: str = Field(min_length=2, max_length=2)
    account_type: AccountType
    currency_code: str = Field(min_length=3, max_length=3)
    account_holder_name: str = Field(min_length=1, max_length=200)
    account_number: str = Field(min_length=4, max_length=64)
    bank_name: str | None = Field(default=None, max_length=160)
    is_default: bool = True


class PayoutAccountResponse(BaseModel):
    """Expose a payout destination without the account secret."""

    vendor_payout_account_id: UUID
    currency_code: str
    account_number_masked: str
    is_default: bool
    verification_status: VerificationStatus


class WarehouseCreateRequest(BaseModel):
    """Describe a seller warehouse."""

    model_config = ConfigDict(extra="forbid")

    vendor_id: UUID
    country_code: str = Field(min_length=2, max_length=2)
    code: str = Field(min_length=1, max_length=40)
    address_line_1: str = Field(min_length=1, max_length=200)
    city_text: str = Field(min_length=1, max_length=120)
    postal_code: str | None = Field(default=None, max_length=20)
    contact_name: str = Field(min_length=1, max_length=160)
    contact_phone: str = Field(min_length=1, max_length=32)
    fulfillment_enabled: bool = False
    pickup_enabled: bool = False
    status: StorefrontStatus = StorefrontStatus.DRAFT


class WarehouseResponse(BaseModel):
    """Expose one seller warehouse."""

    warehouse_id: UUID
    vendor_id: UUID
    country_id: UUID
    code: str
    status: StorefrontStatus
    fulfillment_enabled: bool


class VendorOverviewResponse(BaseModel):
    """Expose the vendor store, payouts, and warehouses for one market."""

    store: StoreResponse | None
    payout_accounts: list[PayoutAccountResponse]
    warehouses: list[WarehouseResponse]

