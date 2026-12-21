"""Expose password sign-in and isolated browser sessions for administrators."""

from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.api.v1.endpoints.auth import (
    _auth_error,
    _cookie_scope,
    _logout,
    _rate_limit_error,
    _refresh,
    _request_error,
    _set_session_cookies,
    get_identity_application,
    login_with_password,
    register_session_routes,
    require_session_portal,
)
from app.api.v1.endpoints.admin import require_admin
from app.api.v1.endpoints.country_admin_onboarding import Onboarding
from app.core.api_routes import PrivateValidationRoute
from app.core.auth_context import AuthContext
from app.core.database import get_db
from app.modules.access.application import AccessApplication
from app.modules.access.catalog import COUNTRY_STAFF_ROLES
from app.modules.access.dependencies import get_access_application, require_authenticated
from app.modules.admin.onboarding_evidence import OnboardingError
from app.modules.admin.onboarding_schemas import AppointmentRole, CountryAdminDashboardSession, CountryAdminLoginResponse
from app.modules.identity.application import IdentityApplication
from app.modules.identity.models import UserAccount
from app.modules.identity.rate_limits import RateLimitExceeded
from app.modules.identity.schemas import AccessTokenResponse, LoginRequest, MessageResponse, PasswordLoginRequest
from app.modules.identity.service import AccountServiceError
from app.modules.identity.types import AccountStatus, AuthPortal
from app.modules.market.repository import DatabaseCountryReader

router = APIRouter(prefix="/admin", tags=["Admin authentication"], route_class=PrivateValidationRoute)
Identity = Annotated[IdentityApplication, Depends(get_identity_application)]
Access = Annotated[AccessApplication, Depends(get_access_application)]
Database = Annotated[Session, Depends(get_db)]
CsrfHeader = Annotated[str | None, Header(alias="X-CSRF-Token")]
_SUPER_REFRESH, _SUPER_CSRF, _ = _cookie_scope(AuthPortal.CUSTOMER, super_admin=True)
_STAFF_REFRESH, _STAFF_CSRF, _ = _cookie_scope(AuthPortal.STAFF)
SuperRefresh = Annotated[str | None, Cookie(alias=_SUPER_REFRESH)]
SuperCsrf = Annotated[str | None, Cookie(alias=_SUPER_CSRF)]
StaffRefresh = Annotated[str | None, Cookie(alias=_STAFF_REFRESH)]
StaffCsrf = Annotated[str | None, Cookie(alias=_STAFF_CSRF)]
_LOGIN_ERRORS = {
    400: {"description": "Choose an active marketplace country."},
    401: {"description": "Credentials or eligibility for the requested administrator portal could not be verified."},
    429: {"description": "Too many sign-in attempts. Retry after the indicated delay."},
}


@router.post(
    "/super-admin/login", response_model=AccessTokenResponse,
    responses={code: error for code, error in _LOGIN_ERRORS.items() if code != 400},
)
def login_super_admin(
    payload: PasswordLoginRequest, request: Request, response: Response, db: Database,
    identity: Identity, access: Access,
) -> AccessTokenResponse:
    """Sign in with an existing account that holds the active global Super Admin role."""
    response.headers["Cache-Control"] = "no-store"
    return login_with_password(
        payload, request, response, db, identity, AuthPortal.CUSTOMER, super_admin_session=True,
        permitted=lambda account: access.assignments.can_sign_in_as_admin(account.user_id, None),
    )


@router.post("/country-admin/login", responses=_LOGIN_ERRORS, include_in_schema=False)
@router.post("/country-staff/login", responses=_LOGIN_ERRORS, include_in_schema=False)
@router.post("/country-team/login", responses=_LOGIN_ERRORS, summary="Sign in to the country team portal")
def login_country_admin(
    payload: LoginRequest, request: Request, response: Response, db: Database,
    identity: Identity, access: Access, onboarding: Onboarding,
) -> CountryAdminLoginResponse:
    """Sign in as a Country Admin or country staff member.

    An `onboarding` session permits access only to the nominee's application.
    An `admin` session includes the normal access token and browser cookies.
    """
    market_error = "Select an active country code from GET /api/v1/market/countries."
    try:
        country = DatabaseCountryReader(db).resolve_country(payload.country_code)
    except KeyError:
        raise _request_error(market_error) from None
    if country.status != "ACTIVE":
        raise _request_error(market_error)
    response.headers["Cache-Control"] = "no-store"
    authentication = identity.authentication
    host = request.client.host if request.client else ""
    ip_hash = identity.digests.digest("ip-address", host)
    role_code = None
    def permitted(account: UserAccount) -> bool:
        nonlocal role_code
        if account.status == AccountStatus.PENDING:
            return True
        role_code = access.assignments.country_staff_role(account.user_id, country.country_id)
        return role_code is not None
    try:
        authentication.require_login_market(payload.country_code)
        account = authentication.verify_credentials(
            payload.identifier, payload.password, ip_hash, AuthPortal.STAFF,
            frozenset({AccountStatus.PENDING, AccountStatus.ACTIVE}),
            permitted=permitted,
        )
        if account.status == AccountStatus.PENDING:
            session = onboarding.resume(account, country.country_id)
            db.commit()
            return session
        if role_code is None:
            raise _auth_error()
        pair = authentication.start_password_session(
            account, device_id=payload.device_id, device_name=payload.device_name, ip_hash=ip_hash,
            user_agent_hash=identity.digests.digest("user-agent", request.headers.get("user-agent", "")),
        )
    except RateLimitExceeded as exc:
        db.rollback()
        raise _rate_limit_error(exc) from exc
    except (AccountServiceError, OnboardingError) as exc:
        db.rollback()
        if exc.code == "IAM_MARKET_UNAVAILABLE":
            raise _request_error(market_error) from exc
        raise _auth_error() from exc
    db.commit()
    csrf_token = _set_session_cookies(response, pair, AuthPortal.STAFF)
    return CountryAdminDashboardSession(
        session_type="admin", role_code=AppointmentRole(role_code),
        access_token=pair.access_token, csrf_token=csrf_token,
    )


@router.post("/super-admin/token/refresh", response_model=AccessTokenResponse)
def refresh_super_admin(
    request: Request, response: Response, db: Database, identity: Identity, access: Access,
    refresh: SuperRefresh = None, csrf: SuperCsrf = None, csrf_header: CsrfHeader = None,
) -> AccessTokenResponse | JSONResponse:
    """Rotate a Super Admin cookie session with the CSRF value returned by login."""
    response.headers["Cache-Control"] = "no-store"
    return _refresh(
        request, response, db, identity, refresh, csrf, csrf_header, AuthPortal.CUSTOMER, super_admin=True,
        permitted=lambda actor: "SUPER_ADMIN" in access.assignments.list_own_role_codes(actor),
    )


@router.post("/country-admin/token/refresh", response_model=AccessTokenResponse, include_in_schema=False)
@router.post("/country-staff/token/refresh", response_model=AccessTokenResponse, include_in_schema=False)
@router.post("/country-team/token/refresh", response_model=AccessTokenResponse, summary="Refresh a country team session")
def refresh_country_admin(
    request: Request, response: Response, db: Database, identity: Identity, access: Access,
    refresh: StaffRefresh = None, csrf: StaffCsrf = None, csrf_header: CsrfHeader = None,
) -> AccessTokenResponse | JSONResponse:
    """Rotate an approved staff cookie session after checking its current role."""
    response.headers["Cache-Control"] = "no-store"
    return _refresh(
        request, response, db, identity, refresh, csrf, csrf_header, AuthPortal.STAFF,
        permitted=lambda actor: bool(
            {"COUNTRY_ADMIN", *COUNTRY_STAFF_ROLES}.intersection(access.assignments.list_own_role_codes(actor))
        ),
    )


@router.post("/super-admin/logout", response_model=MessageResponse)
def logout_super_admin(
    request: Request, response: Response, db: Database, identity: Identity,
    refresh: SuperRefresh = None, csrf: SuperCsrf = None, csrf_header: CsrfHeader = None,
) -> MessageResponse:
    """Revoke the Super Admin browser session without clearing customer or seller cookies."""
    return _logout(
        request, response, db, identity, refresh, csrf, csrf_header, AuthPortal.CUSTOMER, super_admin=True,
    )


@router.post("/country-admin/logout", response_model=MessageResponse, include_in_schema=False)
@router.post("/country-staff/logout", response_model=MessageResponse, include_in_schema=False)
@router.post("/country-team/logout", response_model=MessageResponse, summary="Sign out of the country team portal")
def logout_country_admin(
    request: Request, response: Response, db: Database, identity: Identity,
    refresh: StaffRefresh = None, csrf: StaffCsrf = None, csrf_header: CsrfHeader = None,
) -> MessageResponse:
    """Revoke the current country staff browser session."""
    return _logout(request, response, db, identity, refresh, csrf, csrf_header, AuthPortal.STAFF)


def require_country_staff_session(
    context: Annotated[AuthContext, Depends(require_authenticated)], identity: Identity, access: Access,
) -> None:
    """Limit staff session controls to active country staff accounts."""
    require_session_portal(identity, context, AuthPortal.STAFF)
    if not {"COUNTRY_ADMIN", *COUNTRY_STAFF_ROLES}.intersection(access.assignments.list_own_role_codes(context)):
        raise HTTPException(403, "An active country staff role is required.")


register_session_routes(router, "/super-admin", require_admin, super_admin=True)
register_session_routes(router, "/country-team", require_country_staff_session)
register_session_routes(router, "/country-staff", require_country_staff_session, include_in_schema=False)
register_session_routes(router, "/country-admin", require_country_staff_session, include_in_schema=False)
