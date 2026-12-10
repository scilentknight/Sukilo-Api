"""Resolve the approved evidence requirements for Country Admin appointments."""

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from app.modules.market.repository import DatabaseCountryReader

COUNTRY_ADMIN_POLICY_TYPE = "COUNTRY_ADMIN_ONBOARDING"
DocumentCode = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{1,47}$")]
DocumentLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class CountryAdminPolicyUnavailable(Exception):
    """Report that a market has no usable approved admin checklist."""


class AdminEvidenceRequirement(BaseModel):
    """Describe one approved evidence item for an admin appointment."""

    model_config = ConfigDict(extra="forbid")

    code: DocumentCode
    label: DocumentLabel
    document_number_required: bool = False


class AdminEvidenceAlternatives(BaseModel):
    """Describe a requirement satisfied by one accepted document type."""

    model_config = ConfigDict(extra="forbid")

    code: DocumentCode
    label: DocumentLabel
    options: list[AdminEvidenceRequirement] = Field(min_length=2, max_length=12)


class AdminEvidenceChecklist(BaseModel):
    """Describe a validated, nonempty country checklist."""

    model_config = ConfigDict(extra="forbid")

    documents: list[AdminEvidenceRequirement] = Field(default_factory=list, max_length=12)
    one_of: list[AdminEvidenceAlternatives] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def validate_requirements(self) -> "AdminEvidenceChecklist":
        """Require evidence and prevent ambiguous document or group codes."""
        if not self.documents and not self.one_of:
            raise ValueError("At least one evidence requirement is required.")
        codes = [entry.code for entry in self.documents]
        for group in self.one_of:
            codes.append(group.code)
            codes.extend(option.code for option in group.options)
        if len(codes) != len(set(codes)):
            raise ValueError("Document and group codes must be unique.")
        return self


class CountryAdminPolicy(BaseModel):
    """Expose the exact approved checklist version used for an appointment."""

    country_code: str
    policy_id: UUID
    version: int
    checklist: AdminEvidenceChecklist


def load_country_admin_policy(
    markets: DatabaseCountryReader, country_code: str,
) -> CountryAdminPolicy:
    """Load an effective admin checklist without falling back to seller rules."""
    try:
        country = markets.resolve_country(country_code)
    except KeyError:
        raise CountryAdminPolicyUnavailable from None
    if country.status != "ACTIVE":
        raise CountryAdminPolicyUnavailable
    policy = markets.get_active_policy(country.country_id, COUNTRY_ADMIN_POLICY_TYPE)
    if policy is None:
        raise CountryAdminPolicyUnavailable
    try:
        checklist = AdminEvidenceChecklist.model_validate(policy.payload)
    except ValidationError:
        raise CountryAdminPolicyUnavailable from None
    return CountryAdminPolicy(
        country_code=country.code, policy_id=policy.country_policy_id,
        version=policy.version, checklist=checklist,
    )
