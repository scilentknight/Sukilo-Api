"""Build request-scoped seller services."""

from typing import Annotated

from cryptography.fernet import Fernet
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.auth_context import AuthContext
from app.core.config import settings
from app.core.database import get_db
from app.core.transactions import DatabaseTransaction
from app.modules.access.application import AccessApplicationBuilder
from app.modules.access.dependencies import get_access_application
from app.modules.access.vendor_grants import (
    AssignmentVendorAuthorizer,
    SessionVendorRoleGranter,
)
from app.modules.identity.grants import AuthGrantError
from app.modules.identity.repository import AccountRepository
from app.modules.identity.types import GrantPurpose
from app.modules.market.repository import DatabaseCountryReader
from app.modules.vendor.account_cipher import FernetAccountCipher
from app.modules.vendor.applications import VendorApplicationService
from app.modules.vendor.document_storage import DatabaseDocumentStorage
from app.modules.vendor.errors import VendorServiceError
from app.modules.vendor.invitations import VendorInvitationService
from app.modules.vendor.models.private_document_file import PrivateStaffProof
from app.modules.vendor.onboarding_policy import SellerPolicyService
from app.modules.vendor.repository import VendorRepository
from app.modules.vendor.reviews import VendorReviewService
from app.modules.vendor.storefront import VendorStorefrontService
from app.ports.country import bind_country_reader


def commit_vendor(db: Session, action):
    """Run one seller mutation and commit only after it succeeds."""
    try:
        result = action()
        db.commit()
        return result
    except VendorServiceError as exc:
        db.rollback()
        detail: str | dict[str, str] = str(exc)
        if exc.code is not None:
            detail = {"code": exc.code, "message": str(exc)}
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc
    except AuthGrantError as exc:
        db.rollback()
        raise HTTPException(status_code=401, detail="Step-up grant is unavailable.") from exc
    except Exception:
        db.rollback()
        raise


def get_application_service(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> VendorApplicationService:
    """Build the seller application service for one request."""
    builder = _builder(request)
    countries = bind_country_reader(builder.countries, db)
    return VendorApplicationService(
        VendorRepository(db),
        AccountRepository(db),
        countries,
        DatabaseDocumentStorage(
            db, settings.VENDOR_DOCUMENT_ENCRYPTION_KEY,
            require_encryption=settings.APP_ENV.casefold() == "production",
        ),
        AssignmentVendorAuthorizer(db, builder.clock),
        builder.clock,
        policies=SellerPolicyService(countries, DatabaseCountryReader(db), builder.clock),
    )


def get_seller_policy_service(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> SellerPolicyService:
    """Build the public seller checklist service."""
    builder = _builder(request)
    countries = DatabaseCountryReader(db)
    return SellerPolicyService(countries, countries, builder.clock)


def get_review_service(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    access: Annotated[object, Depends(get_access_application)],
) -> VendorReviewService:
    """Build the seller review service for one request."""
    builder = _builder(request)
    countries = bind_country_reader(builder.countries, db)
    grants = access.assignments.grants
    def consume(token: str, actor: AuthContext, action_class: str) -> None:
        """Consume a session-bound step-up grant."""
        grants.consume(
            token,
            user_id=actor.user_id,
            session_id=actor.session_id,
            purpose=GrantPurpose.STEP_UP,
            action_class=action_class,
            subject_hash=None,
        )
    return VendorReviewService(
        VendorRepository(db),
        AccountRepository(db),
        countries,
        AssignmentVendorAuthorizer(db, builder.clock),
        SessionVendorRoleGranter(db),
        builder.audit_writer,
        DatabaseTransaction(db),
        builder.clock,
        consume,
        allow_noop_audit=settings.APP_ENV.casefold() != "production",
        policies=SellerPolicyService(countries, DatabaseCountryReader(db), builder.clock),
    )


def get_invitation_service(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> VendorInvitationService:
    """Build the staff invitation service for one request."""
    builder = _builder(request)
    return VendorInvitationService(
        VendorRepository(db),
        AccountRepository(db),
        bind_country_reader(builder.countries, db),
        AssignmentVendorAuthorizer(db, builder.clock),
        SessionVendorRoleGranter(db),
        builder.clock,
        storage=DatabaseDocumentStorage(
            db, settings.VENDOR_DOCUMENT_ENCRYPTION_KEY, require_encryption=True, file_model=PrivateStaffProof,
        ),
    )


def get_storefront_service(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> VendorStorefrontService:
    """Build the storefront service for one request."""
    builder = _builder(request)
    return VendorStorefrontService(
        VendorRepository(db),
        bind_country_reader(builder.countries, db),
        AssignmentVendorAuthorizer(db, builder.clock),
        _cipher(request),
        builder.audit_writer,
        DatabaseTransaction(db),
        builder.clock,
    )


def _builder(request: Request) -> AccessApplicationBuilder:
    """Return the process access builder that owns shared adapters."""
    builder = getattr(request.app.state, "access_application_factory", None)
    if not isinstance(builder, AccessApplicationBuilder):
        raise HTTPException(status_code=503, detail="Vendor services are unavailable.")
    return builder


def _cipher(request: Request) -> FernetAccountCipher:
    """Reuse one payout cipher for the application lifetime."""
    cipher = getattr(request.app.state, "vendor_account_cipher", None)
    if isinstance(cipher, FernetAccountCipher):
        return cipher
    configured = (settings.PAYOUT_ENCRYPTION_KEY or "").strip()
    if not configured:
        if settings.APP_ENV.casefold() == "production":
            raise HTTPException(status_code=503, detail="Vendor services are unavailable.")
        configured = Fernet.generate_key().decode("ascii")
    cipher = FernetAccountCipher(configured)
    request.app.state.vendor_account_cipher = cipher
    return cipher
