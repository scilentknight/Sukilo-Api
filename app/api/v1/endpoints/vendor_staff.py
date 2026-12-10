"""Expose vendor staff invitation routes."""

from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status
from sqlalchemy.orm import Session

from app.api.v1.endpoints.auth import get_identity_application
from app.core.auth_context import AuthContext
from app.core.config import settings
from app.core.database import get_db
from app.modules.access.dependencies import require_authenticated
from app.modules.identity.application import IdentityApplication
from app.modules.identity.notifications import StaffInvitationNotification
from app.modules.vendor.dependencies import commit_vendor, get_invitation_service
from app.modules.vendor.errors import VendorServiceError
from app.modules.vendor.invitations import InvitationView, VendorInvitationService
from app.modules.vendor.models import VendorInvitation
from app.modules.vendor.schemas import (
    ChangeVendorStaffRoleRequest,
    InvitationAcceptRequest,
    InvitationCreateRequest,
    InvitationResponse,
    MemberRevokeRequest,
    ReviewReasonRequest,
    VendorStaffApplicationResponse,
    VendorStaffReviewRequest,
)

router = APIRouter(tags=["Vendor staff"])
Actor = Annotated[AuthContext, Depends(require_authenticated)]
Database = Annotated[Session, Depends(get_db)]
Invitations = Annotated[VendorInvitationService, Depends(get_invitation_service)]


@router.post(
    "/invitations",
    response_model=InvitationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_invitation(
    payload: InvitationCreateRequest,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorInvitationService, Depends(get_invitation_service)],
    identity: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> InvitationResponse:
    """Invite staff without revealing whether the email is registered."""
    def create_and_notify() -> InvitationView:
        view = service.invite_by_code(
            context,
            vendor_id=payload.vendor_id,
            country_code=payload.country_code,
            email=payload.email,
            role=payload.role_code,
        )
        _notify_invitee(identity, payload.email, view)
        return view
    view = commit_vendor(db, create_and_notify)
    return _invitation_response(view)


@router.post("/invitations/{invitation_id}/accept", status_code=status.HTTP_204_NO_CONTENT, include_in_schema=False)
@router.post("/onboarding/{invitation_id}/accept", status_code=status.HTTP_204_NO_CONTENT)
def accept_invitation(
    invitation_id: UUID,
    payload: InvitationAcceptRequest,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorInvitationService, Depends(get_invitation_service)],
) -> None:
    """Accept an invitation and open the application without granting reviewed staff access."""
    commit_vendor(
        db,
        lambda: service.accept(context, invitation_id, token=payload.token),
    )


@router.get("/applications")
def list_staff_applications(
    vendor_id: UUID, country_code: Annotated[str, Query(min_length=2, max_length=2)],
    context: Actor, db: Database, service: Invitations,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[VendorStaffApplicationResponse]:
    """List staff applications for a vendor and market the caller manages."""
    rows = commit_vendor(db, lambda: service.list_staff_applications(context, vendor_id, country_code, limit, offset))
    return [_staff_response(row) for row in rows]


@router.get("/applications/{invitation_id}")
@router.get("/onboarding/{invitation_id}", summary="View your vendor staff application")
def read_staff_application(
    invitation_id: UUID, context: Actor, db: Database, service: Invitations,
) -> VendorStaffApplicationResponse:
    """Read the selected role and current staff review status."""
    return _staff_response(commit_vendor(db, lambda: service.staff_application(context, invitation_id)))


@router.put("/applications/{invitation_id}/evidence", include_in_schema=False)
@router.put("/onboarding/{invitation_id}/evidence")
def upload_staff_evidence(
    invitation_id: UUID, file: Annotated[UploadFile, File(description="Optional proof of employment or authorization.")],
    context: Actor, db: Database, service: Invitations,
) -> VendorStaffApplicationResponse:
    """Upload or replace optional private proof before submitting."""
    content = file.file.read(10 * 1024 * 1024 + 1)
    return _staff_response(commit_vendor(db, lambda: service.upload_staff_evidence(context, invitation_id, content)))


@router.get("/applications/{invitation_id}/evidence", response_class=Response)
@router.get("/onboarding/{invitation_id}/evidence", response_class=Response)
def download_staff_evidence(invitation_id: UUID, context: Actor, db: Database, service: Invitations) -> Response:
    """Download a private proof attachment as the nominee or reviewing owner."""
    media_type, content = commit_vendor(db, lambda: service.download_staff_evidence(context, invitation_id))
    suffix = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}[media_type]
    return Response(content, media_type=media_type, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'attachment; filename="staff-proof.{suffix}"',
    })


@router.post("/applications/{invitation_id}/submit", include_in_schema=False)
@router.post("/onboarding/{invitation_id}/submit")
def submit_staff_application(
    invitation_id: UUID, context: Actor, db: Database, service: Invitations,
) -> VendorStaffApplicationResponse:
    """Send an accepted application to the vendor owner, with or without proof."""
    return _staff_response(commit_vendor(db, lambda: service.submit_staff_application(context, invitation_id)))


@router.post("/applications/{invitation_id}/decision")
def review_staff_application(
    invitation_id: UUID, payload: VendorStaffReviewRequest, context: Actor, db: Database, service: Invitations,
) -> VendorStaffApplicationResponse:
    """Approve, request corrections, or reject a submitted vendor staff application."""
    return _staff_response(commit_vendor(
        db, lambda: service.review_staff_application(
            context, invitation_id, payload.decision, payload.reason, payload.submission_revision,
        ),
    ))


@router.patch("/applications/{invitation_id}/role")
def change_staff_role(
    invitation_id: UUID, payload: ChangeVendorStaffRoleRequest, context: Actor, db: Database, service: Invitations,
) -> VendorStaffApplicationResponse:
    """Replace approved staff access in the original vendor and country."""
    return _staff_response(commit_vendor(
        db, lambda: service.replace_staff_role(context, invitation_id, payload.role_code, payload.reason),
    ))


@router.post("/members/{vendor_member_id}/revoke", status_code=status.HTTP_204_NO_CONTENT)
def revoke_member(
    vendor_member_id: UUID,
    payload: MemberRevokeRequest,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorInvitationService, Depends(get_invitation_service)],
) -> None:
    """Suspend a staff member and revoke that country badge."""
    commit_vendor(
        db,
        lambda: service.revoke_by_code(
            context,
            vendor_member_id,
            country_code=payload.country_code,
            reason=payload.reason,
        ),
    )


@router.post("/applications/{invitation_id}/revoke", status_code=status.HTTP_204_NO_CONTENT)
def close_staff_application(
    invitation_id: UUID, payload: ReviewReasonRequest, context: Actor, db: Database, service: Invitations,
) -> None:
    """Cancel an open invitation or remove approved staff access in its market."""
    commit_vendor(db, lambda: service.close_staff_application(context, invitation_id, payload.reason))


def _invitation_response(view: InvitationView) -> InvitationResponse:
    """Copy the one-time invitation token into the response."""
    return InvitationResponse(
        invitation_id=view.invitation_id,
        expires_at=view.expires_at,
        token=view.token,
    )


def _staff_response(row: VendorInvitation) -> VendorStaffApplicationResponse:
    return VendorStaffApplicationResponse.model_validate({
        "invitation_id": row.invitation_id, "staff_role_code": row.staff_role_code,
        "vendor_id": row.vendor_id, "country_id": row.country_id, "email": row.email,
        "review_status": row.review_status, "review_reason": row.review_reason,
        "submission_revision": row.submission_revision,
        "has_evidence": row.evidence_storage_key is not None,
    })


def _notify_invitee(identity: IdentityApplication, email: str, view: InvitationView) -> None:
    sender = getattr(identity.notifications, "send_staff_invitation", None)
    if sender is None:
        raise VendorServiceError(503, "Staff invitation email is unavailable.")
    base = settings.VENDOR_STAFF_SETUP_URL or f"{settings.FRONTEND_URL.rstrip('/')}/vendor/staff/accept"
    parameters = urlencode({"invitation_id": str(view.invitation_id), "token": view.token})
    separator = "&" if "?" in base else "?"
    try:
        sender(StaffInvitationNotification(email, f"{base}{separator}{parameters}", vendor_staff=True))
    except (OSError, RuntimeError) as exc:
        raise VendorServiceError(503, "Staff invitation email could not be sent.") from exc
