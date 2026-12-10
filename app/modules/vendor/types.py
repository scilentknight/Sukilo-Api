"""Define stable vendor domain value types."""

from enum import StrEnum


class VendorStaffRole(StrEnum):
    """List roles a vendor owner may delegate."""

    VENDOR_STAFF = "VENDOR_STAFF"
    VENDOR_CATALOG_STAFF = "VENDOR_CATALOG_STAFF"
    VENDOR_FULFILLMENT_STAFF = "VENDOR_FULFILLMENT_STAFF"
    VENDOR_FINANCE_STAFF = "VENDOR_FINANCE_STAFF"
    VENDOR_MARKETING_STAFF = "VENDOR_MARKETING_STAFF"
    VENDOR_SUPPORT_STAFF = "VENDOR_SUPPORT_STAFF"


class VendorType(StrEnum):
    """Represent the legal form of a seller organization."""

    COMPANY = "COMPANY"
    INDIVIDUAL = "INDIVIDUAL"
    SOLE_TRADER = "SOLE_TRADER"


class VendorStatus(StrEnum):
    """Represent the global lifecycle of a seller organization."""

    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    CLOSED = "CLOSED"


class OnboardingStatus(StrEnum):
    """Represent one country application decision."""

    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    REVIEW = "REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class VerificationStatus(StrEnum):
    """Represent a country or document verification decision."""

    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"


class MemberStatus(StrEnum):
    """Represent membership of one account in one organization."""

    INVITED = "INVITED"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"


class DocumentType(StrEnum):
    """Represent one seller application file type."""

    REGISTRATION = "REGISTRATION"
    TAX = "TAX"
    OWNER_ID = "OWNER_ID"
    BANK = "BANK"
    BRAND_AUTH = "BRAND_AUTH"


class OwnerIdKind(StrEnum):
    """Distinguish the identification supplied in an owner document."""

    CITIZENSHIP_ID = "CITIZENSHIP_ID"
    PASSPORT = "PASSPORT"
    EMIRATES_ID = "EMIRATES_ID"


class LicensingJurisdiction(StrEnum):
    """Distinguish mainland and free-zone licensing authorities."""

    MAINLAND = "MAINLAND"
    FREE_ZONE = "FREE_ZONE"


class AccountType(StrEnum):
    """Represent one payout destination kind."""

    BANK = "BANK"
    WALLET = "WALLET"


class StorefrontStatus(StrEnum):
    """Represent a store or warehouse lifecycle."""

    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
