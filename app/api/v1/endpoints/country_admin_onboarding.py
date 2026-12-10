"""Expose the staff appointment and verification workflow in Swagger."""

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.v1.country_admin_upload import country_admin_upload_openapi, parse_country_admin_upload
from app.api.v1.endpoints.admin import require_admin
from app.api.v1.endpoints.auth import _auth_error, _rate_limit_error, get_identity_application
from app.core.api_routes import PrivateValidationRoute
from app.core.auth_context import AuthContext
from app.core.config import settings
from app.core.database import get_db
from app.modules.access.application import AccessApplication
from app.modules.access.dependencies import get_access_application, require_authenticated
from app.modules.access.service import AssignmentConflictError, AssignmentError
from app.modules.admin.onboarding_evidence import EvidenceUpload, OnboardingError
from app.modules.admin.onboarding_repository import OnboardingRepository
from app.modules.admin.onboarding_schemas import (
    ChangeCountryStaffRoleRequest,
    AcceptInvitationRequest,
    ApplicationDetail,
    ApplicationResponse,
    ApplicationStatus,
    AppointmentRole,
    EvidenceResponse,
    InviteCountryAdminRequest,
    NomineeSessionResponse,
    ReviewCountryAdminRequest,
    InviteCountryStaffRequest,
)
from app.modules.admin.onboarding_service import OnboardingService
from app.modules.identity.application import IdentityApplication
from app.modules.identity.grants import AuthGrantError
from app.modules.identity.rate_limits import RateLimitExceeded
from app.modules.identity.service import AccountServiceError
from app.modules.market.repository import DatabaseCountryReader
from app.ports.country import CountryReference


class OnboardingRoute(PrivateValidationRoute):
    """Translate workflow errors and disable caching of sensitive responses."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        """Wrap request processing without returning traces or SQL parameters."""
        handle = super().get_route_handler()
        async def handler(request: Request) -> Response:
            response = await _handle_errors(handle, request)
            response.headers["Cache-Control"] = "no-store"
            return response
        return handler


async def _handle_errors(handle: Callable[[Request], Awaitable[Response]], request: Request) -> Response:
    try:
        return await handle(request)
    except OnboardingError as exc:
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
        if exc.status == 429:
            headers = {"Retry-After": "60"}
        raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}, headers=headers) from None
    except RateLimitExceeded as exc:
        raise _rate_limit_error(exc) from None
    except AccountServiceError:
        raise _auth_error() from None
    except (AssignmentConflictError, IntegrityError):
        raise HTTPException(409, "The request conflicts with an existing staff account or role assignment.") from None
    except AuthGrantError:
        raise HTTPException(403, "The step-up grant is invalid, expired, or already used. Request a new grant.") from None
    except AssignmentError:
        raise HTTPException(403, "This Country Admin role could not be granted.") from None


router = APIRouter(
    prefix="/admin/country-admin-onboarding", tags=["Country Admin onboarding"],
    route_class=OnboardingRoute,
    responses={
        401: {"description": "A valid session or invitation is required."},
        403: {"description": "The caller lacks the required scope, role, or step-up grant."},
        409: {"description": "The request conflicts with the current application, checklist, or staff record."},
    },
)
staff_router = APIRouter(
    prefix="/admin/countries/{country_code}/staff", tags=["Country staff onboarding"],
    route_class=OnboardingRoute, responses=router.responses,
)
applicant_router = APIRouter(
    tags=["Country Admin & Staff — My Application"],
    route_class=OnboardingRoute, responses=router.responses,
)
_INVITATION_RESPONSES = {
    503: {"description": "Invitation email could not be delivered or is not configured."},
}
_EVIDENCE_DOWNLOAD_RESPONSES = {
    200: {
        "description": "Private submitted document, returned as a download.",
        "content": {
            media_type: {"schema": {"type": "string", "format": "binary"}}
            for media_type in ("application/pdf", "image/jpeg", "image/png")
        },
    },
    404: {"description": "No matching submitted document belongs to this application."},
}
_onboarding_bearer = HTTPBearer(
    scheme_name="CountryOnboardingToken", auto_error=False,
    description="Paste the onboarding_token from Accept Invitation or Country Admin login. It is not an IAM access token.",
)
Database = Annotated[Session, Depends(get_db)]
Identity = Annotated[IdentityApplication, Depends(get_identity_application)]
SuperAdmin = Annotated[AuthContext, Depends(require_admin)]
Access = Annotated[AccessApplication, Depends(get_access_application)]
NomineeToken = Annotated[HTTPAuthorizationCredentials | None, Security(_onboarding_bearer)]
ApplicationId = Annotated[UUID, Path(description="Application UUID from the invitation or review queue.")]
DocumentId = Annotated[UUID, Path(description="Document UUID from the submitted application's document list.")]


def get_onboarding_service(db: Database, identity: Identity) -> OnboardingService:
    """Compose the request-scoped staff workflow and its private adapters."""
    setup_url = settings.COUNTRY_ADMIN_SETUP_URL or f"{settings.FRONTEND_URL.rstrip('/')}/admin/country-admin/setup"
    return OnboardingService(
        OnboardingRepository(db), identity, DatabaseCountryReader(db),
        document_key=settings.COUNTRY_ADMIN_DOCUMENT_ENCRYPTION_KEY, setup_url=setup_url,
        production=settings.APP_ENV.casefold() == "production",
    )


Onboarding = Annotated[OnboardingService, Depends(get_onboarding_service)]


@router.post("/applications", status_code=201, responses=_INVITATION_RESPONSES)
def invite_country_admin(
    payload: InviteCountryAdminRequest, actor: SuperAdmin, service: Onboarding, db: Database,
) -> ApplicationResponse:
    """Create a pending staff account and email a one-time setup link for an active market."""
    row = service.invite(actor, payload)
    result = service.summary(row)
    db.commit()
    return result


@router.get("/applications")
def list_country_admin_applications(
    actor: SuperAdmin, service: Onboarding,
    country_code: Annotated[str | None, Query(pattern=r"^[A-Za-z]{2}$", description="Filter by market.")] = None,
    status: Annotated[ApplicationStatus | None, Query(description="Filter by onboarding status.")] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="Maximum returned applications.")] = 25,
    offset: Annotated[int, Query(ge=0, description="Number of applications to skip.")] = 0,
) -> list[ApplicationResponse]:
    """List staff applications for Super Admin review."""
    del actor
    return service.list(country_code, status, limit, offset)


@router.get("/applications/{application_id}")
def read_country_admin_application(
    application_id: ApplicationId, actor: SuperAdmin, service: Onboarding,
) -> ApplicationDetail:
    """Show the pinned policy, submitted evidence metadata, and prior decisions."""
    del actor
    return service.detail(service.get(application_id))


@router.post("/applications/{application_id}/resend-invitation")
def resend_country_admin_invitation(
    application_id: ApplicationId, actor: SuperAdmin, service: Onboarding, db: Database,
) -> ApplicationResponse:
    """Invalidate the previous setup link and resend an unaccepted invitation."""
    del actor
    result = service.summary(service.resend(application_id))
    db.commit()
    return result


@router.get(
    "/applications/{application_id}/documents/{document_id}",
    response_class=Response, responses=_EVIDENCE_DOWNLOAD_RESPONSES,
)
def download_country_admin_document(
    application_id: ApplicationId, document_id: DocumentId, actor: SuperAdmin, service: Onboarding,
) -> Response:
    """Download only submitted evidence as an attachment after Super Admin authorization."""
    del actor
    media_type, content = service.document(application_id, document_id)
    return _evidence_download(document_id, media_type, content)


def _evidence_download(document_id: UUID, media_type: str, content: bytes) -> Response:
    extension = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}[media_type]
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="evidence-{document_id}.{extension}"',
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/applications/{application_id}/decision")
def review_country_admin_application(
    application_id: ApplicationId, payload: ReviewCountryAdminRequest, actor: SuperAdmin,
    service: Onboarding, db: Database, access: Access,
    step_up: Annotated[str | None, Header(
        alias="X-Step-Up-Grant", description="Required on approval; use the grant for iam.assignment.grant.",
    )] = None,
) -> ApplicationDetail:
    """Approve, request corrections, or reject the exact submitted revision.

    For approval, use the **Step-up verification** section to request and
    verify a code for `iam.assignment.grant`, then supply the returned grant
    in `X-Step-Up-Grant`. Corrections and rejection require a reason, not a grant.
    """
    row = service.get(application_id, lock=True)
    service.decide(actor, row, payload, access.assignments, step_up)
    db.commit()
    access.assignments.commit_invalidations()
    return service.detail(row)


def require_staff_market(
    country_code: Annotated[str, Path(pattern=r"^[A-Za-z]{2}$", description="The Country Admin's assigned market.")],
    db: Database,
    actor: Annotated[AuthContext, Depends(require_authenticated)],
    access: Access,
) -> tuple[AuthContext, CountryReference]:
    """Authorize staff management for an active Country Admin in the requested market."""
    try:
        country = DatabaseCountryReader(db).resolve_country(country_code)
    except KeyError:
        raise HTTPException(404, "Market is unavailable.") from None
    if not access.assignments.can_sign_in_as_admin(actor.user_id, country.country_id):
        raise HTTPException(403, "An active Country Admin assignment in this market is required.")
    return actor, country


StaffMarket = Annotated[tuple[AuthContext, CountryReference], Depends(require_staff_market)]


@staff_router.post("/applications", status_code=201, responses=_INVITATION_RESPONSES)
def invite_country_staff(
    payload: InviteCountryStaffRequest, scope: StaffMarket, service: Onboarding, db: Database,
) -> ApplicationResponse:
    """Invite staff into a selected role and email a one-time setup link."""
    actor, country = scope
    invitation = InviteCountryAdminRequest(country_code=country.code, **payload.model_dump(exclude={"role_code"}))
    result = service.summary(service.invite_staff(actor, invitation, AppointmentRole(payload.role_code)))
    db.commit()
    return result


@staff_router.get("/applications")
def list_country_staff(
    scope: StaffMarket, service: Onboarding,
    status: Annotated[ApplicationStatus | None, Query(description="Filter by onboarding status.")] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="Maximum returned applications.")] = 25,
    offset: Annotated[int, Query(ge=0, description="Number of applications to skip.")] = 0,
) -> list[ApplicationResponse]:
    """List non-admin staff appointments in the assigned market."""
    _, country = scope
    return service.list(country.code, status, limit, offset, role=None)


@staff_router.get("/applications/{application_id}")
def read_country_staff(application_id: ApplicationId, scope: StaffMarket, service: Onboarding) -> ApplicationDetail:
    """Read a staff application, pinned checklist, and prior decisions."""
    _, country = scope
    return service.detail(service.get(application_id, role=None, country_id=country.country_id))


@staff_router.post("/applications/{application_id}/resend-invitation")
def resend_country_staff_invitation(
    application_id: ApplicationId, scope: StaffMarket, service: Onboarding, db: Database,
) -> ApplicationResponse:
    """Replace an unaccepted staff invitation link."""
    _, country = scope
    result = service.summary(service.resend(application_id, role=None, country_id=country.country_id))
    db.commit()
    return result


@staff_router.get(
    "/applications/{application_id}/documents/{document_id}",
    response_class=Response, responses=_EVIDENCE_DOWNLOAD_RESPONSES,
)
def download_country_staff_evidence(
    application_id: ApplicationId, document_id: DocumentId, scope: StaffMarket, service: Onboarding,
) -> Response:
    """Download submitted staff evidence from the assigned market."""
    _, country = scope
    media_type, content = service.document(
        application_id, document_id, role=None, country_id=country.country_id,
    )
    return _evidence_download(document_id, media_type, content)


@staff_router.post("/applications/{application_id}/decision")
def review_country_staff(
    application_id: ApplicationId, payload: ReviewCountryAdminRequest, scope: StaffMarket,
    service: Onboarding, db: Database, access: Access,
    step_up: Annotated[str | None, Header(
        alias="X-Step-Up-Grant", description="Required on approval; use the grant for iam.assignment.grant.",
    )] = None,
) -> ApplicationDetail:
    """Approve, request corrections, or reject a submitted country staff appointment.

    To approve, complete Step-up verification as the Country Admin who is
    submitting the decision and use the grant for `iam.assignment.grant`.
    To request corrections or reject, enter a reason the applicant can act on.
    """
    actor, country = scope
    row = service.get(application_id, lock=True, role=None, country_id=country.country_id)
    service.decide(actor, row, payload, access.assignments, step_up)
    db.commit()
    access.assignments.commit_invalidations()
    return service.detail(row)


@staff_router.patch("/applications/{application_id}/role")
def change_country_staff_role(
    application_id: ApplicationId, payload: ChangeCountryStaffRoleRequest, scope: StaffMarket,
    service: Onboarding, db: Database, access: Access,
    step_up: Annotated[str, Header(
        alias="X-Step-Up-Grant", description="Fresh step-up grant for `iam.assignment.grant`.",
    )],
) -> ApplicationResponse:
    """Replace an approved staff member's role in the assigned country."""
    actor, country = scope
    row = service.get(application_id, lock=True, role=None, country_id=country.country_id)
    service.replace_staff_role(
        actor, row, AppointmentRole(payload.role_code), payload.reason, access.assignments, step_up,
    )
    db.commit()
    access.assignments.commit_invalidations()
    return service.summary(row)


@router.post("/nominee/accept", include_in_schema=False)
@applicant_router.post("/accept", summary="Accept a country staff invitation")
def accept_country_admin_invitation(
    payload: AcceptInvitationRequest, service: Onboarding, db: Database,
) -> NomineeSessionResponse:
    """Set a staff password from the email invitation and get an onboarding-only token."""
    result = service.accept(payload.application_id, payload.invitation_token, payload.new_password)
    db.commit()
    return result


@router.get("/nominee/me", include_in_schema=False)
@applicant_router.get("/me", summary="View your country staff onboarding checklist")
def read_country_admin_nominee(service: Onboarding, credentials: NomineeToken) -> ApplicationDetail:
    """Read the nominee's own checklist, submission status, and review reasons."""
    return service.detail(service.nominee(_credential(credentials)), nominee=True)


async def read_nominee_upload(
    request: Request, service: Onboarding, credentials: NomineeToken,
) -> EvidenceUpload:
    """Authenticate before parsing the bounded multipart request."""
    await run_in_threadpool(service.nominee, _credential(credentials))
    return await parse_country_admin_upload(request)


@router.post("/nominee/documents", status_code=201, include_in_schema=False)
@applicant_router.post("/documents", status_code=201, openapi_extra=country_admin_upload_openapi(), responses={
    413: {"description": "The upload exceeded the 10 MiB limit."},
    415: {"description": "Use multipart/form-data with a PDF, JPEG, or PNG file."},
})
def upload_country_admin_document(
    service: Onboarding, credentials: NomineeToken, db: Database,
    upload: Annotated[EvidenceUpload, Depends(read_nominee_upload)],
) -> EvidenceResponse:
    """Upload or replace an accepted document while the application is editable."""
    row = service.nominee(_credential(credentials), lock=True)
    result = EvidenceResponse.model_validate(service.upload(row, upload))
    db.commit()
    return result


@router.post("/nominee/submit", include_in_schema=False)
@applicant_router.post("/submit", summary="Submit your country staff application")
def submit_country_admin_evidence(
    service: Onboarding, credentials: NomineeToken, db: Database,
) -> ApplicationDetail:
    """Validate the checklist and submit it to the authorized reviewer."""
    row = service.nominee(_credential(credentials), lock=True)
    service.submit(row)
    db.commit()
    return service.detail(row, nominee=True)


def _credential(credentials: HTTPAuthorizationCredentials | None) -> str | None:
    return credentials.credentials if credentials else None
