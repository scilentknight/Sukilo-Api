"""Expose seller application routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status

from app.api.v1.seller_document_upload import (
    SellerDocumentUpload,
    parse_seller_document_upload,
    seller_document_request_body,
)
from app.core.api_routes import PrivateValidationRoute
from app.core.auth_context import AuthContext
from app.core.database import get_db
from app.modules.access.dependencies import require_authenticated
from app.modules.vendor.applications import ApplicationView, DocumentView, VendorApplicationService
from app.modules.vendor.dependencies import (
    commit_vendor,
    get_application_service,
    get_seller_policy_service,
)
from app.modules.vendor.onboarding_policy import SellerChecklist, SellerPolicyService
from app.modules.vendor.schemas import (
    ApplicationCreateRequest,
    ApplicationResponse,
    ApplicationUpdateRequest,
    BusinessDetailsResponse,
    BusinessDetailsUpdateRequest,
    DocumentResponse,
    SubmitApplicationRequest,
)
from app.modules.vendor.types import VendorType
from sqlalchemy.orm import Session

router = APIRouter(prefix="/vendor", tags=["Vendor"], route_class=PrivateValidationRoute)
_PRIVATE_HEADERS = {"Cache-Control": "no-store"}


@router.get("/onboarding/requirements/{country_code}", response_model=SellerChecklist)
def onboarding_requirements(
    country_code: str,
    vendor_type: VendorType,
    db: Annotated[Session, Depends(get_db)],
    policies: Annotated[SellerPolicyService, Depends(get_seller_policy_service)],
) -> SellerChecklist:
    """Return the effective seller checklist for one country and entity type."""
    return commit_vendor(db, lambda: policies.get_checklist(country_code, vendor_type))


@router.post(
    "/applications",
    response_model=ApplicationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_application(
    payload: ApplicationCreateRequest,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> ApplicationResponse:
    """Create a draft seller application for one country."""
    view = commit_vendor(
        db,
        lambda: service.create_draft(
            context,
            country_code=payload.country_code,
            legal_name=payload.legal_name,
            display_name=payload.display_name,
            vendor_type=payload.vendor_type,
            vendor_id=payload.vendor_id,
        ),
    )
    return _application_response(view)


@router.patch("/applications/{vendor_country_id}", response_model=ApplicationResponse)
def update_application(
    vendor_country_id: UUID,
    payload: ApplicationUpdateRequest,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> ApplicationResponse:
    """Update a draft or review application."""
    view = commit_vendor(
        db,
        lambda: service.update_draft(
            context,
            vendor_country_id,
            expected_version=payload.expected_version,
            legal_name=payload.legal_name,
            display_name=payload.display_name,
            vendor_type=payload.vendor_type,
        ),
    )
    return _application_response(view)


@router.post(
    "/applications/{vendor_country_id}/documents",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
    openapi_extra=seller_document_request_body(),
    responses={
        400: {"description": "The multipart request could not be read."},
        413: {"description": "The uploaded file exceeds 10 MiB."},
        415: {"description": "Send the file as multipart/form-data."},
    },
)
def add_document(
    vendor_country_id: UUID,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    upload: Annotated[SellerDocumentUpload, Depends(parse_seller_document_upload)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> DocumentResponse:
    """Upload one private document using the file picker and document fields."""
    metadata = upload.metadata
    view = commit_vendor(
        db,
        lambda: service.add_document(
            context,
            vendor_country_id,
            document_type=metadata.document_type,
            document_number=metadata.document_number,
            content=upload.content,
            media_type=upload.media_type,
            owner_id_kind=metadata.owner_id_kind,
            expires_at=metadata.expires_at,
        ),
    )
    return _document_response(view)


@router.post(
    "/applications/{vendor_country_id}/submit",
    response_model=ApplicationResponse,
)
def submit_application(
    vendor_country_id: UUID,
    payload: SubmitApplicationRequest,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> ApplicationResponse:
    """Submit one country application without granting a seller badge."""
    view = commit_vendor(
        db,
        lambda: service.submit(
            context,
            vendor_country_id,
            terms_version=payload.terms_version,
            policy_version=payload.policy_version,
        ),
    )
    return _application_response(view)


@router.get("/applications", response_model=list[ApplicationResponse])
def list_own_applications(
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> list[ApplicationResponse]:
    """List the signed-in user's own seller applications."""
    views = commit_vendor(db, lambda: service.list_own_applications(context))
    return [_application_response(view) for view in views]


@router.get("/applications/{vendor_country_id}", response_model=ApplicationResponse)
def read_application(
    vendor_country_id: UUID,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> ApplicationResponse:
    """Return an application without storage keys."""
    view = commit_vendor(db, lambda: service.get_application(context, vendor_country_id))
    return _application_response(view)


@router.get(
    "/applications/{vendor_country_id}/business-details", response_model=BusinessDetailsResponse,
)
def read_business_details(
    vendor_country_id: UUID,
    response: Response,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> BusinessDetailsResponse:
    """Read the private details as the applicant or a country reviewer."""
    view = commit_vendor(db, lambda: service.get_business_details(context, vendor_country_id))
    response.headers.update(_PRIVATE_HEADERS)
    return BusinessDetailsResponse.model_validate(view, from_attributes=True)


@router.put(
    "/applications/{vendor_country_id}/business-details", response_model=BusinessDetailsResponse,
)
def save_business_details(
    vendor_country_id: UUID,
    payload: BusinessDetailsUpdateRequest,
    response: Response,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> BusinessDetailsResponse:
    """Replace private details for the applicant's editable country draft."""
    view = commit_vendor(
        db, lambda: service.save_business_details(context, vendor_country_id, **payload.model_dump()),
    )
    response.headers.update(_PRIVATE_HEADERS)
    return BusinessDetailsResponse.model_validate(view, from_attributes=True)


@router.get(
    "/applications/{vendor_country_id}/documents/{vendor_document_id}",
    response_model=DocumentResponse,
)
def read_document(
    vendor_country_id: UUID,
    vendor_document_id: UUID,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> DocumentResponse:
    """Return document metadata or hide a guessed identifier."""
    view = commit_vendor(
        db,
        lambda: service.get_document(context, vendor_country_id, vendor_document_id),
    )
    return _document_response(view)


@router.get(
    "/applications/{vendor_country_id}/documents/{vendor_document_id}/content",
    response_class=Response,
    responses={200: {
        "description": "Original file as an attachment, with its detected format when recognized.",
        "content": {
            media_type: {"schema": {"type": "string", "format": "binary"}}
            for media_type in ("application/pdf", "image/jpeg", "image/png", "application/octet-stream")
        },
    }},
)
def download_document(
    vendor_country_id: UUID,
    vendor_document_id: UUID,
    context: Annotated[AuthContext, Depends(require_authenticated)],
    db: Annotated[Session, Depends(get_db)],
    service: Annotated[VendorApplicationService, Depends(get_application_service)],
) -> Response:
    """Download private evidence without exposing the storage locator."""
    data = commit_vendor(
        db, lambda: service.download_document(context, vendor_country_id, vendor_document_id),
    )
    media_type, extension = _download_format(data)
    return Response(
        content=data, media_type=media_type,
        headers={
            **_PRIVATE_HEADERS,
            "Content-Disposition": f'attachment; filename="seller-document-{vendor_document_id}.{extension}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _download_format(content: bytes) -> tuple[str, str]:
    for signature, media_type, extension in (
        (b"%PDF-", "application/pdf", "pdf"),
        (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
        (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    ):
        if content.startswith(signature):
            return media_type, extension
    return "application/octet-stream", "bin"


def _application_response(view: ApplicationView) -> ApplicationResponse:
    """Copy an application view into the public response."""
    return ApplicationResponse(
        vendor_id=view.vendor_id,
        vendor_country_id=view.vendor_country_id,
        country_id=view.country_id,
        country_code=view.country_code,
        legal_name=view.legal_name,
        display_name=view.display_name,
        vendor_type=view.vendor_type,
        vendor_status=view.vendor_status,
        onboarding_status=view.onboarding_status,
        selling_enabled=view.selling_enabled,
        payout_enabled=view.payout_enabled,
        version=view.version,
        documents=[_document_response(document) for document in view.documents],
        onboarding_policy_version=view.onboarding_policy_version,
        review_reason=view.review_reason,
    )


def _document_response(view: DocumentView) -> DocumentResponse:
    """Copy document metadata and omit the storage key."""
    return DocumentResponse(
        vendor_document_id=view.vendor_document_id,
        document_type=view.document_type,
        verification_status=view.verification_status,
        owner_id_kind=view.owner_id_kind,
        expires_at=view.expires_at,
    )
