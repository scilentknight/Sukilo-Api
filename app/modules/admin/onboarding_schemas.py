"""Describe Country Admin onboarding requests and safe response fields."""

from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StringConstraints, model_validator

from app.modules.admin.onboarding_policy import CountryAdminPolicy
from app.modules.identity.schemas import AccessTokenResponse, MarketCode, NewPassword, RegistrationName


class ApplicationStatus(StrEnum):
    """Track a nominee from invitation through a terminal review result."""

    INVITED = "INVITED"
    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"
    CORRECTIONS_REQUIRED = "CORRECTIONS_REQUIRED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ReviewDecision(StrEnum):
    """Identify the available outcomes for a submitted revision."""

    APPROVED = "APPROVED"
    CORRECTIONS_REQUIRED = "CORRECTIONS_REQUIRED"
    REJECTED = "REJECTED"


class AppointmentRole(StrEnum):
    """Identify the role assigned by the invitation workflow."""

    COUNTRY_ADMIN = "COUNTRY_ADMIN"
    COUNTRY_OPERATIONS = "COUNTRY_OPERATIONS"
    COUNTRY_CATALOG_MODERATOR = "COUNTRY_CATALOG_MODERATOR"
    COUNTRY_FINANCE = "COUNTRY_FINANCE"
    COUNTRY_MARKETING = "COUNTRY_MARKETING"
    MODERATOR_SUPPORT = "MODERATOR_SUPPORT"


CountryStaffRole = Literal[
    "COUNTRY_OPERATIONS", "COUNTRY_CATALOG_MODERATOR", "COUNTRY_FINANCE",
    "COUNTRY_MARKETING", "MODERATOR_SUPPORT",
]


class StaffContactRequest(BaseModel):
    """Provide a staff nominee's work contact details."""

    model_config = ConfigDict(extra="forbid")

    first_name: RegistrationName = Field(description="Nominee's given name.")
    last_name: RegistrationName = Field(description="Nominee's family name.")
    email: EmailStr = Field(description="Work email that receives the one-time setup link.")
    phone_e164: str = Field(
        pattern=r"^\+[1-9][0-9]{6,14}$", description="Contact number in international E.164 format.",
        examples=["+9779801234567"],
    )


class InviteCountryStaffRequest(StaffContactRequest):
    """Invite a nominee into a country-scoped staff role."""

    role_code: CountryStaffRole = Field(
        default="COUNTRY_OPERATIONS", description="Country staff role to grant after approval.",
    )


class ChangeCountryStaffRoleRequest(BaseModel):
    """Replace one approved staff appointment role."""

    model_config = ConfigDict(extra="forbid")

    role_code: CountryStaffRole = Field(description="New role in the staff member's existing country.")
    reason: str = Field(min_length=1, max_length=500, description="Reason for the audited role change.")


class InviteCountryAdminRequest(StaffContactRequest):
    """Provide contact details and the country to administer."""

    country_code: MarketCode = Field(description="Market to administer after approval.", examples=["NP"])


class AcceptInvitationRequest(BaseModel):
    """Exchange a one-time email invitation for a restricted onboarding session."""

    model_config = ConfigDict(extra="forbid")

    application_id: UUID = Field(description="Copy from the invitation link.")
    invitation_token: str = Field(min_length=43, max_length=43, repr=False, description="Copy from the link.")
    new_password: NewPassword = Field(repr=False, description="Your new staff password, 8–128 characters.")


class NomineeSessionResponse(BaseModel):
    """Return a short-lived token usable only on Country Admin nominee routes."""

    onboarding_token: str = Field(repr=False, description="Paste into Swagger's CountryOnboardingToken authorization.")
    expires_at: datetime
    application_id: UUID


class CountryAdminOnboardingSession(NomineeSessionResponse):
    """Return access to an application without granting administrator access."""

    session_type: Literal["onboarding"] = Field(description="Open the onboarding flow, not the dashboard.")
    application_status: ApplicationStatus = Field(description="Current stage of the nominee's application.")


class CountryAdminDashboardSession(AccessTokenResponse):
    """Return the normal IAM session for an approved Country Admin."""

    session_type: Literal["admin"] = Field(description="Open the dashboard for the assigned country.")
    role_code: AppointmentRole = Field(description="Select the workspace for this country role.")


CountryAdminLoginResponse = Annotated[
    CountryAdminOnboardingSession | CountryAdminDashboardSession, Field(discriminator="session_type"),
]


class ReviewCountryAdminRequest(BaseModel):
    """Apply a decision to the exact evidence revision reviewed."""

    model_config = ConfigDict(extra="forbid")

    submission_revision: int = Field(ge=1, description="Revision from the application detail response.")
    decision: ReviewDecision
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)] | None = Field(
        default=None,
        description="Required for corrections or rejection. Tell the nominee what needs attention; omit private ID numbers.",
    )

    @model_validator(mode="after")
    def require_explanation(self) -> Self:
        """Require an actionable explanation for a non-approval decision."""
        if self.decision != ReviewDecision.APPROVED and self.reason is None:
            raise ValueError("Enter a reason when requesting corrections or rejecting an application.")
        return self


class EvidenceResponse(BaseModel):
    """Expose evidence metadata without private bytes or document numbers."""

    model_config = ConfigDict(from_attributes=True)

    document_id: UUID
    code: str
    revision: int
    media_type: str
    expires_on: date | None
    uploaded_at: datetime


class DecisionResponse(BaseModel):
    """Expose when and by whom a submitted revision was reviewed."""

    model_config = ConfigDict(from_attributes=True)

    revision: int
    decision: ReviewDecision
    reason: str | None
    decided_by: UUID
    decided_at: datetime


class ApplicationResponse(BaseModel):
    """Show safe appointment status and contact details."""

    application_id: UUID
    user_id: UUID
    country_code: str
    role_code: AppointmentRole
    first_name: str | None
    last_name: str | None
    email: str | None
    phone_e164: str | None
    status: ApplicationStatus
    submission_revision: int
    invitation_expires_at: datetime
    created_at: datetime
    updated_at: datetime


class ApplicationDetail(ApplicationResponse):
    """Show the pinned checklist, evidence metadata, and review history."""

    policy: CountryAdminPolicy
    documents: list[EvidenceResponse]
    decisions: list[DecisionResponse]
