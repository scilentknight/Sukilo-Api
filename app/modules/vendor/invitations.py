"""Invite, accept, and revoke vendor staff."""

import hashlib
import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from app.core.auth_context import AuthContext
from app.core.identifiers import IdentifierValidationError, normalize_email
from app.modules.access.vendor_grants import VendorAuthorizer, VendorRoleGranter
from app.modules.identity.types import AccountStatus, AuthPortal
from app.modules.vendor.applications import AccountReader
from app.modules.vendor.errors import VendorServiceError
from app.modules.vendor.models import VendorInvitation, VendorMember
from app.modules.vendor.repository import VendorRepository
from app.modules.vendor.types import MemberStatus, VendorStaffRole
from app.ports.country import CountryReader
from app.ports.document_storage import DocumentStorage

_INVITE_TTL = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class InvitationView:
    """Expose a new invitation and its one-time raw token."""

    invitation_id: UUID
    expires_at: datetime
    token: str


class VendorInvitationService:
    """Create staff access only after the invited account accepts."""

    def __init__(
        self,
        repository: VendorRepository,
        accounts: AccountReader,
        countries: CountryReader,
        authorizer: VendorAuthorizer,
        grants: VendorRoleGranter,
        clock: Callable[[], datetime],
        *,
        storage: DocumentStorage | None = None,
    ) -> None:
        """Initialize invitation dependencies."""
        self.repository = repository
        self.accounts = accounts
        self.countries = countries
        self.authorizer = authorizer
        self.grants = grants
        self.clock = clock
        self.storage = storage

    def invite(
        self,
        actor: AuthContext,
        *,
        vendor_id: UUID,
        country_id: UUID,
        email: str,
        role: VendorStaffRole | None = None,
    ) -> InvitationView:
        """Invite an email without revealing whether an account exists."""
        self._require_owner(actor, vendor_id, country_id, "vendor.staff.invite")
        try:
            normalized = normalize_email(email)
        except IdentifierValidationError as exc:
            raise VendorServiceError(422, "Email address is invalid.") from exc
        if role is not None and self.repository.get_vendor(vendor_id, for_update=True) is None:
            raise VendorServiceError(404, "The vendor is unavailable.")
        now = self.clock()
        if self.repository.find_open_invitation(vendor_id, country_id, normalized, now):
            raise VendorServiceError(409, "An invitation is already open.")
        account = self.accounts.get_by_email(normalized, portal=AuthPortal.VENDOR)
        user_id = getattr(account, "user_id", None)
        if account is not None and getattr(account, "status", None) != AccountStatus.ACTIVE:
            user_id = None
        token = secrets.token_urlsafe(32)
        expires_at = now + _INVITE_TTL
        invitation = VendorInvitation(
            invitation_id=uuid4(),
            vendor_id=vendor_id,
            country_id=country_id,
            email=normalized,
            user_id=user_id,
            token_hash=_hash_token(token),
            expires_at=expires_at,
            created_by=actor.user_id,
            staff_role_code=role,
            review_status="INVITED" if role is not None else None,
        )
        self.repository.add_invitation(invitation)
        if role is None and user_id is not None and self.repository.get_member_for_user(vendor_id, user_id) is None:
            self.repository.add_member(
                VendorMember(
                    vendor_id=vendor_id,
                    user_id=user_id,
                    status=MemberStatus.INVITED,
                    invited_at=now,
                )
            )
        return InvitationView(invitation.invitation_id, expires_at, token)

    def invite_by_code(
        self,
        actor: AuthContext,
        *,
        vendor_id: UUID,
        country_code: str,
        email: str,
        role: VendorStaffRole | None = None,
    ) -> InvitationView:
        """Resolve the market code and invite staff for that country."""
        try:
            country = self.countries.resolve_country(country_code)
        except (KeyError, ValueError, UnicodeError) as exc:
            raise VendorServiceError(422, "Country is unavailable.") from exc
        return self.invite(
            actor,
            vendor_id=vendor_id,
            country_id=country.country_id,
            email=email,
            role=role,
        )

    def accept(
        self,
        actor: AuthContext,
        invitation_id: UUID,
        *,
        token: str,
    ) -> UUID:
        """Accept one invitation and grant staff access for that country."""
        invitation = self.repository.get_invitation(invitation_id, for_update=True)
        if invitation is None or not hmac.compare_digest(invitation.token_hash, _hash_token(token)):
            raise VendorServiceError(404, "Invitation is unavailable.")
        if invitation.revoked_at is not None or invitation.accepted_at is not None:
            raise VendorServiceError(409, "Invitation can no longer be accepted.")
        now = self.clock()
        if invitation.expires_at <= now:
            raise VendorServiceError(409, "Invitation can no longer be accepted.")
        account = self.accounts.get_by_id(actor.user_id, for_update=True)
        if (getattr(account, "status", None) != AccountStatus.ACTIVE
                or getattr(account, "portal", None) != AuthPortal.VENDOR):
            raise VendorServiceError(
                403, "Register and sign in with a seller account to accept the invitation.",
                code="VENDOR_ACCOUNT_REQUIRED",
            )
        email = getattr(account, "email", None)
        if invitation.user_id is not None and invitation.user_id != actor.user_id:
            raise VendorServiceError(404, "Invitation is unavailable.")
        if invitation.user_id is None and email != invitation.email:
            raise VendorServiceError(404, "Invitation is unavailable.")
        invitation.user_id = actor.user_id
        invitation.accepted_at = now
        if invitation.staff_role_code is not None:
            if email != invitation.email:
                raise VendorServiceError(404, "Invitation is unavailable.")
            invitation.review_status = "DRAFT"
            return invitation.invitation_id
        self._activate_member(invitation, now)
        self.grants.grant_vendor_staff(
            actor.user_id, invitation.vendor_id, invitation.country_id, invitation.created_by,
        )
        return invitation.invitation_id

    def _activate_member(self, invitation: VendorInvitation, now: datetime) -> None:
        user_id = invitation.user_id
        if user_id is None:
            raise VendorServiceError(409, "The invited account has not accepted.")
        member = self.repository.get_member_for_user(
            invitation.vendor_id,
            user_id,
            for_update=True,
        )
        if member is None:
            member = VendorMember(
                vendor_id=invitation.vendor_id,
                user_id=user_id,
                status=MemberStatus.ACTIVE,
                invited_at=now,
                accepted_at=now,
            )
            self.repository.add_member(member)
        else:
            member.status = MemberStatus.ACTIVE
            member.accepted_at = now

    def staff_application(self, actor: AuthContext, invitation_id: UUID) -> VendorInvitation:
        """Return a reviewed-flow application to the nominee or its vendor owner."""
        row = self._reviewed_invitation(invitation_id)
        if row.accepted_at is None or row.user_id != actor.user_id:
            self._require_owner(actor, row.vendor_id, row.country_id, "vendor.staff.invite")
        return row

    def list_staff_applications(
        self, actor: AuthContext, vendor_id: UUID, country_code: str, limit: int, offset: int,
    ) -> list[VendorInvitation]:
        """List staff applications only for the managed vendor and country."""
        try:
            country_id = self.countries.resolve_country(country_code).country_id
        except (KeyError, ValueError, UnicodeError) as exc:
            raise VendorServiceError(422, "Country is unavailable.") from exc
        self._require_owner(actor, vendor_id, country_id, "vendor.staff.invite")
        return self.repository.list_staff_applications(vendor_id, country_id, limit, offset)

    def upload_staff_evidence(self, actor: AuthContext, invitation_id: UUID, content: bytes) -> VendorInvitation:
        """Store optional proof of employment or authorization in an editable application."""
        row = self._editable_staff_application(actor, invitation_id)
        if not content or len(content) > 10 * 1024 * 1024:
            raise VendorServiceError(422, "Upload a non-empty document of at most 10 MB.")
        media_type = _proof_media_type(content)
        if self.storage is None:
            raise VendorServiceError(503, "Private document storage is unavailable.")
        key = self.storage.put_private(content, media_type)
        self.repository.replace_staff_evidence(row, key)
        return row

    def download_staff_evidence(self, actor: AuthContext, invitation_id: UUID) -> tuple[str, bytes]:
        """Download proof only as its nominee or the reviewing vendor owner."""
        row = self.staff_application(actor, invitation_id)
        if (
            row.evidence_storage_key is None
            or (row.user_id != actor.user_id and row.review_status not in {"SUBMITTED", "APPROVED"})
        ):
            raise VendorServiceError(404, "Staff evidence is unavailable.")
        if self.storage is None:
            raise VendorServiceError(503, "Private document storage is unavailable.")
        try:
            content = self.storage.open_private(row.evidence_storage_key)
        except KeyError as exc:
            raise VendorServiceError(404, "Staff evidence is unavailable.") from exc
        return _proof_media_type(content), content

    def submit_staff_application(self, actor: AuthContext, invitation_id: UUID) -> VendorInvitation:
        """Submit a staff application with or without the optional evidence."""
        row = self._editable_staff_application(actor, invitation_id)
        row.review_status = "SUBMITTED"
        row.submission_revision += 1
        row.review_reason = None
        return row

    def review_staff_application(
        self, actor: AuthContext, invitation_id: UUID, decision: str, reason: str | None, revision: int,
    ) -> VendorInvitation:
        """Decide a submitted application and assign the selected role only on approval."""
        row = self._managed_staff_application(actor, invitation_id)
        if row.review_status != "SUBMITTED":
            raise VendorServiceError(409, "Submit the staff application before review.")
        if row.submission_revision != revision:
            raise VendorServiceError(409, "Reload the latest staff submission before review.")
        cleaned = (reason or "").strip()
        if decision == "APPROVED":
            self._assign_staff_role(actor, row, VendorStaffRole(row.staff_role_code), "Staff application approved.")
        elif decision not in {"CORRECTIONS_REQUIRED", "REJECTED"} or not cleaned:
            raise VendorServiceError(422, "Provide a reason for rejection or requested corrections.")
        row.review_status = decision
        row.review_reason = cleaned or None
        return row

    def replace_staff_role(
        self, actor: AuthContext, invitation_id: UUID, role: VendorStaffRole, reason: str,
    ) -> VendorInvitation:
        """Change approved staff access without reopening the document review."""
        row = self._managed_staff_application(actor, invitation_id)
        if row.review_status != "APPROVED":
            raise VendorServiceError(409, "Approve the staff application before changing its role.")
        cleaned = reason.strip()
        if not cleaned:
            raise VendorServiceError(422, "Provide a reason for the role change.")
        self._assign_staff_role(actor, row, role, cleaned)
        row.staff_role_code = role
        return row

    def close_staff_application(self, actor: AuthContext, invitation_id: UUID, reason: str) -> None:
        """Cancel an application or revoke an approved staff assignment."""
        row = self._managed_staff_application(actor, invitation_id)
        cleaned = reason.strip()
        if not cleaned:
            raise VendorServiceError(422, "Provide a reason for closing the staff application.")
        if row.review_status == "APPROVED" and row.user_id is not None:
            member = self.repository.get_member_for_user(row.vendor_id, row.user_id)
            if member is None:
                raise VendorServiceError(409, "The approved staff membership is unavailable.")
            self.revoke(actor, member.vendor_member_id, country_id=row.country_id, reason=cleaned)
        else:
            row.revoked_at = self.clock()
            row.review_reason = cleaned

    def _assign_staff_role(
        self, actor: AuthContext, row: VendorInvitation, role: VendorStaffRole, reason: str,
    ) -> None:
        vendor = self.repository.get_vendor(row.vendor_id)
        if row.user_id is None or vendor is None or row.user_id in {actor.user_id, vendor.created_by_user_id}:
            raise VendorServiceError(403, "The organization owner cannot be assigned a staff role.")
        account = self.accounts.get_by_id(row.user_id, for_update=True)
        if (
            getattr(account, "status", None) != AccountStatus.ACTIVE
            or getattr(account, "portal", None) != AuthPortal.VENDOR
            or getattr(account, "email", None) != row.email
        ):
            raise VendorServiceError(409, "The invited seller account is no longer available.")
        self._activate_member(row, self.clock())
        self.grants.apply_vendor_staff_role(row.user_id, row.vendor_id, row.country_id, actor.user_id, role, reason)

    def _reviewed_invitation(self, invitation_id: UUID, *, lock: bool = False) -> VendorInvitation:
        row = self.repository.get_invitation(invitation_id, for_update=lock)
        if row is None or row.staff_role_code is None or row.revoked_at is not None:
            raise VendorServiceError(404, "Staff application is unavailable.")
        return row

    def _editable_staff_application(self, actor: AuthContext, invitation_id: UUID) -> VendorInvitation:
        row = self._reviewed_invitation(invitation_id, lock=True)
        if row.accepted_at is None or row.user_id != actor.user_id:
            raise VendorServiceError(404, "Staff application is unavailable.")
        if row.review_status not in {"DRAFT", "CORRECTIONS_REQUIRED", "REJECTED"}:
            raise VendorServiceError(409, "The staff application cannot be edited.")
        return row

    def _managed_staff_application(self, actor: AuthContext, invitation_id: UUID) -> VendorInvitation:
        row = self._reviewed_invitation(invitation_id, lock=True)
        self._require_owner(actor, row.vendor_id, row.country_id, "vendor.staff.invite")
        return row

    def revoke_by_code(
        self,
        actor: AuthContext,
        vendor_member_id: UUID,
        *,
        country_code: str,
        reason: str,
    ) -> None:
        """Resolve the market code and revoke staff in that country."""
        try:
            country = self.countries.resolve_country(country_code)
        except (KeyError, ValueError, UnicodeError) as exc:
            raise VendorServiceError(422, "Country is unavailable.") from exc
        self.revoke(
            actor,
            vendor_member_id,
            country_id=country.country_id,
            reason=reason,
        )

    def revoke(
        self,
        actor: AuthContext,
        vendor_member_id: UUID,
        *,
        country_id: UUID,
        reason: str,
    ) -> None:
        """Suspend a staff member and revoke that country badge."""
        cleaned = reason.strip()
        if not cleaned:
            raise VendorServiceError(422, "Revocation reason is required.")
        member = self.repository.get_member(vendor_member_id)
        if member is None:
            raise VendorServiceError(404, "Membership is unavailable.")
        vendor = self.repository.get_vendor(member.vendor_id)
        if vendor is None:
            raise VendorServiceError(404, "Membership is unavailable.")
        if member.user_id == vendor.created_by_user_id:
            raise VendorServiceError(403, "The organization owner cannot be revoked here.")
        self._require_owner(actor, member.vendor_id, country_id, "vendor.staff.revoke")
        self.repository.revoke_staff_applications(member.vendor_id, country_id, member.user_id, self.clock())
        self.accounts.get_by_id(member.user_id, for_update=True)
        self.grants.bind_staff_management(actor.user_id, country_id)
        for role in VendorStaffRole:
            assignment_id = self.grants.find_active_assignment(member.user_id, member.vendor_id, country_id, role)
            if assignment_id is not None:
                self.grants.revoke_assignment(assignment_id, actor.user_id, cleaned)

    def _require_owner(
        self,
        actor: AuthContext,
        vendor_id: UUID,
        country_id: UUID,
        permission: str,
    ) -> None:
        """Require the owner badge for this vendor and country."""
        if not self.authorizer.allows(actor, permission, country_id, vendor_id):
            raise VendorServiceError(403, "Staff management is outside this vendor.")


def _hash_token(token: str) -> str:
    """Hash an invitation token so the raw value is not stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _proof_media_type(content: bytes) -> str:
    for signature, media_type in (
        (b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
    ):
        if content.startswith(signature):
            return media_type
    raise VendorServiceError(422, "Upload proof as a PDF, PNG, or JPEG file.")
