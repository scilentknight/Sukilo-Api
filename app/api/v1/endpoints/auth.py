"""Expose thin HTTP routes for identity authentication workflows."""

import secrets
from collections.abc import Callable
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Body,
    Cookie,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    Security,
    status,
)
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.api_routes import PrivateValidationRoute
from app.core.auth_context import AuthContext
from app.core.config import settings
from app.core.database import get_db
from app.modules.identity.application import IdentityApplication
from app.modules.identity.grants import AuthGrantError
from app.modules.identity.mail import clear_development_code, take_development_code
from app.modules.identity.models import UserAccount
from app.modules.identity.otp import OtpCodeInvalidError, OtpError
from app.modules.identity.passwords import PasswordPolicyError
from app.modules.identity.rate_limits import RateLimitExceeded
from app.modules.identity.schemas import (
    AccessTokenResponse,
    ChallengeAcceptedResponse,
    LoginRequest,
    PasswordLoginRequest,
    MessageResponse,
    OTP_EXAMPLES,
    OtpRequest,
    OtpResendRequest,
    OtpVerifyRequest,
    OtpVerifyResponse,
    PasswordForgotRequest,
    PasswordResetRequest,
    RegisterRequest,
    RevokeAllRequest,
    SessionResponse,
    SocialAccessTokenResponse,
    SocialChallengeResponse,
    SocialLoginRequest,
    StepUpRequest,
    VendorOtpVerifyRequest,
)
from app.modules.identity.service import AccountServiceError
from app.modules.identity.sessions import SessionError, TokenPair
from app.modules.identity.social_login import (
    SocialEmailConflict,
    SocialEmailUnverified,
    SocialLoginCommand,
    SocialLoginService,
    SocialMarketUnavailable,
)
from app.modules.identity.social_tokens import (
    SocialProvider,
    SocialProviderUnavailable,
    SocialTokenInvalid,
)
from app.modules.identity.tokens import TokenError
from app.modules.identity.types import AuthPortal, OtpPurpose

router = APIRouter(prefix="/auth", tags=["Customer authentication"], route_class=PrivateValidationRoute)
vendor_auth_router = APIRouter(
    prefix="/vendor", tags=["Vendor Owner & Staff — Authentication"], route_class=PrivateValidationRoute,
)
_VENDOR_REFRESH_COOKIE = f"{settings.AUTH_COOKIE_NAME}_vendor"
_VENDOR_CSRF_COOKIE = f"{settings.AUTH_CSRF_COOKIE_NAME}_vendor"
_bearer_auth = HTTPBearer(
    scheme_name="SukiloBearer", auto_error=False,
    description="Paste only the access_token from login. Swagger adds the Bearer prefix.",
)
_WRONG_OTP = "Incorrect code. Enter the latest code you received."
_REGISTRATION_OTP_UNAVAILABLE = (
    "This verification request can't be used. Request a new code in the same portal."
)
_RECOVERY_OTP_UNAVAILABLE = "This reset code can't be used. Request a new code from Forgot Password."
_RESEND_UNAVAILABLE = "Couldn't resend the code. Use the latest challenge ID or restart registration."
_AUTH_RESPONSES = {
    429: {
        "description": "Wait for the number of seconds in `Retry-After` before trying again.",
        "headers": {"Retry-After": {"schema": {"type": "integer"}, "description": "Seconds until retry."}},
    },
    503: {"description": "Authentication or email delivery is temporarily unavailable."},
}
_REGISTER_RESPONSES = {
    **_AUTH_RESPONSES,
    202: {"description": (
        "Request accepted. This does not confirm that an account was created or an email was sent. "
        "Use the challenge ID from the actual response. `dev_code` is only included when "
        "an OTP is saved to the local development outbox."
    )},
    400: {"description": "Registration is unavailable for the selected country or locale."},
}
_LOGIN_RESPONSES = {
    **_AUTH_RESPONSES,
    400: {"description": "The selected market is unavailable. Check the market countries endpoint."},
    401: {"description": "The credentials were not accepted. No account details are disclosed."},
}
_OTP_RESEND_RESPONSES = {
    **_AUTH_RESPONSES,
    400: {
        "description": "The registration challenge cannot be used to resend a code.",
        "content": {"application/json": {"example": {"detail": _RESEND_UNAVAILABLE}}},
    },
}
_OTP_VERIFY_RESPONSES = {
    **_AUTH_RESPONSES,
    400: {
        "description": "The code did not match or the challenge cannot be used.",
        "content": {"application/json": {"examples": {
            "incorrect_code": {"value": {"detail": _WRONG_OTP}},
            "registration_challenge": {"value": {"detail": _REGISTRATION_OTP_UNAVAILABLE}},
            "reset_challenge": {"value": {"detail": _RECOVERY_OTP_UNAVAILABLE}},
        }}},
    },
    200: {
        "description": "Registration activates the account. Reset verification returns a grant.",
        "content": {"application/json": {"examples": {
            "registered": {"value": {"verified": True, "grant": None}},
            "password_reset": {"value": {"verified": True, "grant": "<one-time grant from this call>"}},
        }}},
    },
}


def get_identity_application(
    request: Request,
    db: Session = Depends(get_db),
) -> IdentityApplication:
    """Build request-scoped identity services from application composition."""
    factory = getattr(request.app.state, "identity_application_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication services are unavailable.",
        )
    return factory(db)


def get_auth_context(
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_auth)],
) -> AuthContext:
    """Validate a bearer token and return tenant-neutral identity context."""
    if credentials is None:
        raise _auth_error()
    try:
        return application.authenticate(
            credentials.credentials.strip(),
            uuid4(),
        )
    except (TokenError, SessionError) as exc:
        raise _auth_error() from exc


def _accepted(challenge_id: UUID) -> ChallengeAcceptedResponse:
    """Attach a development code only when mail was saved locally."""
    code = take_development_code()
    if settings.APP_ENV.casefold() == "production":
        code = None
    return ChallengeAcceptedResponse(challenge_id=challenge_id, dev_code=code)


@router.post(
    "/register",
    response_model=ChallengeAcceptedResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_REGISTER_RESPONSES,
)
def register(
    payload: RegisterRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> ChallengeAcceptedResponse:
    """Create a pending customer account. Copy `challenge_id` into `/auth/otp/verify` with purpose `REGISTER`."""
    return _register_account(payload, db, application, AuthPortal.CUSTOMER)


@vendor_auth_router.post(
    "/register", response_model=ChallengeAcceptedResponse, response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED, responses=_REGISTER_RESPONSES,
)
def register_vendor(
    payload: RegisterRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> ChallengeAcceptedResponse:
    """Create a separate seller account, even if the same email is used by a customer."""
    return _register_account(payload, db, application, AuthPortal.VENDOR)


def _register_account(
    payload: RegisterRequest, db: Session, application: IdentityApplication, portal: AuthPortal,
) -> ChallengeAcceptedResponse:
    clear_development_code()
    try:
        challenge_id = application.registration.register(
            portal=portal,
            **payload.model_dump(exclude={"password_confirmation"}),
        )
        db.commit()
        return _accepted(challenge_id)
    except RateLimitExceeded as exc:
        db.rollback()
        clear_development_code()
        raise _rate_limit_error(exc) from exc
    except (AccountServiceError, PasswordPolicyError) as exc:
        db.rollback()
        clear_development_code()
        if isinstance(exc, AccountServiceError) and exc.code == "IAM_MARKET_UNAVAILABLE":
            raise _request_error("Registration is unavailable for this country or locale.") from exc
        raise _request_error(str(exc)) from exc
    except RuntimeError as exc:
        db.rollback()
        clear_development_code()
        if str(exc) != "Email delivery failed.":
            raise
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email delivery failed. Try again.",
        ) from exc


@router.post(
    "/otp/request",
    response_model=ChallengeAcceptedResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED,
)
def request_otp(
    payload: OtpRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> ChallengeAcceptedResponse:
    """Request an enumeration-safe recovery OTP."""
    return _request_recovery(
        payload.identifier, payload.country_code, payload.locale_code,
        db, application, AuthPortal.CUSTOMER,
    )

@router.post(
    "/otp/resend",
    response_model=ChallengeAcceptedResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_OTP_RESEND_RESPONSES,
)
def resend_registration_otp(
    payload: OtpResendRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[
        IdentityApplication,
        Depends(get_identity_application),
    ],
) -> ChallengeAcceptedResponse:
    """Resend a customer registration OTP; use the new ID and code returned in the 202 response."""
    return _resend_otp(payload, db, application, AuthPortal.CUSTOMER)


@vendor_auth_router.post(
    "/otp/resend", response_model=ChallengeAcceptedResponse, response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED, responses=_OTP_RESEND_RESPONSES,
)
def resend_vendor_registration_otp(
    payload: OtpResendRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> ChallengeAcceptedResponse:
    """Resend a vendor registration OTP; use the new ID and code in `/vendor/otp/verify`."""
    return _resend_otp(payload, db, application, AuthPortal.VENDOR)


def _resend_otp(
    payload: OtpResendRequest, db: Session, application: IdentityApplication, portal: AuthPortal,
) -> ChallengeAcceptedResponse:
    clear_development_code()
    try:
        challenge_id = application.registration.resend_registration_otp(
            payload.challenge_id, portal=portal,
        )
        db.commit()
        return _accepted(challenge_id)
    except RateLimitExceeded as exc:
        db.rollback()
        clear_development_code()
        raise _rate_limit_error(exc) from exc
    except (OtpError, AccountServiceError) as exc:
        db.rollback()
        clear_development_code()
        raise _request_error(_RESEND_UNAVAILABLE) from exc
    except RuntimeError as exc:
        db.rollback()
        clear_development_code()
        if str(exc) != "Email delivery failed.":
            raise
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email delivery failed. Try again.",
        ) from exc


@router.post(
    "/otp/verify", response_model=OtpVerifyResponse, summary="Verify a one-time code",
    responses={**_OTP_VERIFY_RESPONSES, 401: {"description": "Authorize first for protected OTP purposes."}},
    openapi_extra={"security": [{}]},
)
def verify_otp(
    payload: Annotated[OtpVerifyRequest, Body(openapi_examples={
        **OTP_EXAMPLES,
        "country_admin_approval": {
            "summary": "Verify a step-up code for Country Admin approval",
            "value": {
                **OTP_EXAMPLES["register"]["value"],
                "purpose": "STEP_UP",
                "action_class": "iam.assignment.grant",
            },
        },
    })],
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_auth)],
) -> OtpVerifyResponse:
    """Verify a code for customer registration, password recovery, or a protected action.

    Swagger starts with the vendor approval example. Choose a different example
    for registration, password recovery, or another protected action.
    For `STEP_UP`, use the session that requested the code and include its
    `action_class`. Send the returned `grant` in `X-Step-Up-Grant`.
    """
    return _verify_code(payload, db, application, credentials, AuthPortal.CUSTOMER)


@vendor_auth_router.post("/otp/verify", response_model=OtpVerifyResponse, responses=_OTP_VERIFY_RESPONSES)
def verify_vendor_otp(
    payload: Annotated[VendorOtpVerifyRequest, Body(openapi_examples=OTP_EXAMPLES)],
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> OtpVerifyResponse:
    """Verify a vendor code. `REGISTER` activates the identity; `RESET` returns a grant for `/vendor/password/reset`."""
    return _verify_code(payload, db, application, None, AuthPortal.VENDOR)


def _verify_code(
    payload: OtpVerifyRequest | VendorOtpVerifyRequest,
    db: Session,
    application: IdentityApplication,
    credentials: HTTPAuthorizationCredentials | None,
    portal: AuthPortal,
) -> OtpVerifyResponse:
    try:
        grant = _verify_otp_by_purpose(
            payload, application, credentials.credentials if credentials else None, portal,
        )
        db.commit()
        return OtpVerifyResponse(grant=grant)
    except RateLimitExceeded as exc:
        db.rollback()
        raise _rate_limit_error(exc) from exc
    except OtpCodeInvalidError as exc:
        db.commit()
        raise _request_error(_WRONG_OTP) from exc
    except (TokenError, SessionError) as exc:
        db.rollback()
        raise _auth_error() from exc
    except (OtpError, AccountServiceError) as exc:
        db.rollback()
        if payload.purpose == OtpPurpose.REGISTER:
            raise _request_error(_REGISTRATION_OTP_UNAVAILABLE) from exc
        if payload.purpose == OtpPurpose.RESET:
            raise _request_error(_RECOVERY_OTP_UNAVAILABLE) from exc
        raise _request_error(str(exc)) from exc


@router.post("/login", response_model=AccessTokenResponse, responses=_LOGIN_RESPONSES)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> AccessTokenResponse:
    """Sign in to the customer portal. Copy `access_token` into Swagger's Authorize dialog."""
    return login_with_password(
        payload, request, response, db, application, AuthPortal.CUSTOMER, country_code=payload.country_code,
    )


@router.post(
    "/social/{provider}/challenge", response_model=SocialChallengeResponse,
    summary="Start Google or Apple sign-in", responses=_AUTH_RESPONSES,
)
def start_social_login(
    provider: SocialProvider,
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> SocialChallengeResponse:
    """Return a nonce for the provider SDK and a challenge token for Sukilo."""
    host = request.client.host if request.client else ""
    try:
        challenge = _social(application).start(provider, application.digests.digest("ip-address", host))
        db.commit()
    except RateLimitExceeded as exc:
        raise _rate_limit_error(exc) from exc
    except SocialProviderUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return SocialChallengeResponse.model_validate(challenge)


@router.post(
    "/social/{provider}/login", response_model=SocialAccessTokenResponse,
    summary="Sign up or sign in with Google or Apple",
    responses={
        **_AUTH_RESPONSES,
        400: {"description": "Login or signup is not enabled for the selected market or locale."},
        401: {"description": "The ID token or one-time challenge was not accepted."},
        409: {"description": "Sign in using the method already associated with this email."},
    },
)
def social_login(
    provider: SocialProvider,
    payload: SocialLoginRequest,
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> SocialAccessTokenResponse:
    """Exchange the provider ID token and matching challenge for a customer session."""
    host = request.client.host if request.client else ""
    command = SocialLoginCommand(
        provider=provider, **payload.model_dump(),
        ip_hash=application.digests.digest("ip-address", host),
        user_agent_hash=application.digests.digest("user-agent", request.headers.get("user-agent", "")),
    )
    try:
        pair, is_new = _social(application).login(command)
        db.commit()
    except RateLimitExceeded as exc:
        db.rollback()
        raise _rate_limit_error(exc) from exc
    except (
        SocialMarketUnavailable, SocialProviderUnavailable, SocialTokenInvalid,
        SocialEmailConflict, SocialEmailUnverified,
    ) as exc:
        db.rollback()
        raise _social_error(exc) from exc
    response.headers["Cache-Control"] = "no-store"
    return SocialAccessTokenResponse(
        access_token=pair.access_token, is_new_account=is_new,
        csrf_token=_set_session_cookies(response, pair, AuthPortal.CUSTOMER),
    )


def _social(application: IdentityApplication) -> SocialLoginService:
    if application.social is None:
        raise SocialProviderUnavailable("This sign-in provider is not configured.")
    return application.social


def _social_error(error: Exception) -> HTTPException:
    if isinstance(error, SocialProviderUnavailable):
        return HTTPException(status_code=503, detail=str(error))
    if isinstance(error, SocialMarketUnavailable):
        return _request_error("Sign-in or registration is unavailable for this market or locale.")
    if isinstance(error, SocialEmailConflict):
        return HTTPException(status_code=409, detail="Use your existing Sukilo sign-in method.")
    if isinstance(error, SocialEmailUnverified):
        return HTTPException(status_code=422, detail="Use a provider account with a verified email, or sign up by email.")
    return HTTPException(status_code=401, detail="Sign-in could not be verified. Start a new sign-in attempt.")


@vendor_auth_router.post(
    "/login", response_model=AccessTokenResponse,
    responses={
        **_LOGIN_RESPONSES,
        401: {"description": "Use your seller account credentials. Reset the seller password if needed."},
    },
)
def login_vendor(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> AccessTokenResponse:
    """Sign in to the seller portal as a vendor owner or staff member.

    Invitees can use their seller session to accept and submit a staff
    application. They receive the assigned staff permissions only after the
    vendor owner approves the application and they sign in again.
    """
    return login_with_password(
        payload, request, response, db, application, AuthPortal.VENDOR, country_code=payload.country_code,
    )


def login_with_password(
    payload: PasswordLoginRequest, request: Request, response: Response,
    db: Session, application: IdentityApplication, portal: AuthPortal,
    *, country_code: str | None = None, permitted: Callable[[UserAccount], bool] | None = None,
    super_admin_session: bool = False,
) -> AccessTokenResponse:
    """Issue a session after successful credentials and any portal eligibility check."""
    try:
        client_host = request.client.host if request.client is not None else ""
        user_agent = request.headers.get("user-agent", "")
        pair = application.authentication.login(
            identifier=payload.identifier,
            password=payload.password,
            country_code=country_code,
            device_id=payload.device_id,
            device_name=payload.device_name,
            ip_hash=application.digests.digest("ip-address", client_host),
            user_agent_hash=application.digests.digest(
                "user-agent",
                user_agent,
            ),
            portal=portal,
            **({"permitted": permitted} if permitted is not None else {}),
        )
        db.commit()
        csrf_token = _set_session_cookies(response, pair, portal, super_admin=super_admin_session)
        return AccessTokenResponse(
            access_token=pair.access_token,
            csrf_token=csrf_token,
        )
    except RateLimitExceeded as exc:
        db.rollback()
        raise _rate_limit_error(exc) from exc
    except AccountServiceError as exc:
        db.rollback()
        if exc.code == "IAM_MARKET_UNAVAILABLE":
            raise _request_error("Select an active country code from GET /api/v1/market/countries.") from exc
        raise _auth_error() from exc


@router.post(
    "/password/forgot",
    response_model=ChallengeAcceptedResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_AUTH_RESPONSES,
)
def forgot_password(
    payload: PasswordForgotRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> ChallengeAcceptedResponse:
    """Request a customer recovery code. Use `/auth/otp/verify` with purpose `RESET`; an unknown email also returns 202."""
    return _request_recovery(
        str(payload.email), payload.country_code, payload.locale_code,
        db, application, AuthPortal.CUSTOMER,
    )


@vendor_auth_router.post(
    "/password/forgot", response_model=ChallengeAcceptedResponse, response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED, responses=_AUTH_RESPONSES,
)
def forgot_vendor_password(
    payload: PasswordForgotRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> ChallengeAcceptedResponse:
    """Request a seller-only reset code. Verify it via `/vendor/otp/verify` with purpose `RESET`."""
    return _request_recovery(
        str(payload.email), payload.country_code, payload.locale_code,
        db, application, AuthPortal.VENDOR,
    )


def _request_recovery(
    email: str, country_code: str, locale_code: str,
    db: Session, application: IdentityApplication, portal: AuthPortal,
) -> ChallengeAcceptedResponse:
    clear_development_code()
    try:
        challenge_id = application.recovery.request(
            email=email, locale_code=locale_code, country_code=country_code, portal=portal,
        )
        db.commit()
        return _accepted(challenge_id)
    except RateLimitExceeded as exc:
        db.rollback()
        clear_development_code()
        raise _rate_limit_error(exc) from exc
    except RuntimeError as exc:
        db.rollback()
        clear_development_code()
        if str(exc) != "Email delivery failed.":
            raise
        raise HTTPException(status_code=503, detail="Email delivery failed. Try again.") from exc


_RESET_RESPONSES = {
    400: {"description": "Use a fresh RESET grant from the matching portal's OTP verification."},
}


@router.post("/password/reset", response_model=MessageResponse, responses=_RESET_RESPONSES)
def reset_password(
    payload: PasswordResetRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> MessageResponse:
    """Reset the shared account password using the grant from `/auth/otp/verify`. Sign in again afterward."""
    return _reset_password(payload, db, application, AuthPortal.CUSTOMER)


@vendor_auth_router.post("/password/reset", response_model=MessageResponse, responses=_RESET_RESPONSES)
def reset_vendor_password(
    payload: PasswordResetRequest,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> MessageResponse:
    """Reset the shared account password using the grant from `/vendor/otp/verify`. Sign in again afterward."""
    return _reset_password(payload, db, application, AuthPortal.VENDOR)


def _reset_password(
    payload: PasswordResetRequest, db: Session, application: IdentityApplication, portal: AuthPortal,
) -> MessageResponse:
    try:
        application.recovery.reset(
            raw_grant=payload.grant,
            new_password=payload.new_password,
            locale_code=payload.locale_code,
            portal=portal,
        )
        db.commit()
        return MessageResponse(message="Password was reset.")
    except (AuthGrantError, AccountServiceError, PasswordPolicyError) as exc:
        db.rollback()
        raise _request_error(
            "This reset grant is unavailable. Verify a new recovery code in the same portal and copy its grant.",
        ) from exc


@router.post(
    "/step-up/request",
    summary="Request a step-up code",
    response_model=ChallengeAcceptedResponse,
    response_model_exclude_none=True,
    status_code=status.HTTP_202_ACCEPTED,
)
def request_step_up(
    payload: StepUpRequest,
    context: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> ChallengeAcceptedResponse:
    """Confirm your password and send a one-time code to your account email.

    Select the Swagger request example for your action and replace the example
    password with your own. For Country Admin approval, sign in as Super Admin.
    Verify the returned `challenge_id` at `POST /api/v1/auth/otp/verify` with
    purpose `STEP_UP` and the same `action_class`.
    """
    clear_development_code()
    try:
        challenge_id = application.request_step_up(
            context=context,
            password=payload.password,
            locale_code=payload.locale_code,
        )
        db.commit()
        return _accepted(challenge_id)
    except RateLimitExceeded as exc:
        db.rollback()
        clear_development_code()
        raise _rate_limit_error(exc) from exc
    except TokenError as exc:
        db.rollback()
        clear_development_code()
        raise _auth_error() from exc


@router.post("/token/refresh", response_model=AccessTokenResponse)
def refresh_token(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
    refresh_token: Annotated[str | None, Cookie(alias=settings.AUTH_COOKIE_NAME)] = None,
    csrf_cookie: Annotated[
        str | None,
        Cookie(alias=settings.AUTH_CSRF_COOKIE_NAME),
    ] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> AccessTokenResponse | JSONResponse:
    """Rotate a cookie refresh token under origin and CSRF checks."""
    return _refresh(
        request, response, db, application, refresh_token, csrf_cookie, csrf_header, AuthPortal.CUSTOMER,
    )


@vendor_auth_router.post("/token/refresh", response_model=AccessTokenResponse)
def refresh_vendor_token(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
    refresh_token: Annotated[str | None, Cookie(alias=_VENDOR_REFRESH_COOKIE)] = None,
    csrf_cookie: Annotated[str | None, Cookie(alias=_VENDOR_CSRF_COOKIE)] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> AccessTokenResponse | JSONResponse:
    """Refresh the vendor browser session using the vendor cookies and X-CSRF-Token."""
    return _refresh(
        request, response, db, application, refresh_token, csrf_cookie, csrf_header, AuthPortal.VENDOR,
    )


def _refresh(
    request: Request, response: Response, db: Session, application: IdentityApplication,
    refresh_token: str | None, csrf_cookie: str | None, csrf_header: str | None, portal: AuthPortal,
    *, super_admin: bool = False, permitted: Callable[[AuthContext], bool] | None = None,
) -> AccessTokenResponse | JSONResponse:
    _require_cookie_csrf(request, csrf_cookie, csrf_header)
    if refresh_token is None:
        raise _auth_error()
    try:
        pair = application.sessions.rotate(refresh_token, portal=portal)
        if permitted is not None:
            actor = application.authenticate(pair.access_token, uuid4())
            if not permitted(actor):
                application.sessions.revoke_owned(actor.user_id, actor.session_id)
                raise SessionError("Admin role is no longer active.")
        db.commit()
        csrf_token = _set_session_cookies(response, pair, portal, super_admin=super_admin)
        return AccessTokenResponse(
            access_token=pair.access_token,
            csrf_token=csrf_token,
        )
    except SessionError:
        db.commit()
        denied = _auth_error()
        error = JSONResponse(
            status_code=denied.status_code, content={"detail": denied.detail}, headers=denied.headers,
        )
        _clear_session_cookies(error, portal, super_admin=super_admin)
        return error


@router.post("/logout", response_model=MessageResponse)
def logout(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
    refresh_token: Annotated[str | None, Cookie(alias=settings.AUTH_COOKIE_NAME)] = None,
    csrf_cookie: Annotated[
        str | None,
        Cookie(alias=settings.AUTH_CSRF_COOKIE_NAME),
    ] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> MessageResponse:
    """Revoke the current cookie session and clear browser credentials."""
    return _logout(
        request, response, db, application, refresh_token, csrf_cookie, csrf_header, AuthPortal.CUSTOMER,
    )


@vendor_auth_router.post("/logout", response_model=MessageResponse)
def logout_vendor(
    request: Request,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
    refresh_token: Annotated[str | None, Cookie(alias=_VENDOR_REFRESH_COOKIE)] = None,
    csrf_cookie: Annotated[str | None, Cookie(alias=_VENDOR_CSRF_COOKIE)] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> MessageResponse:
    """Sign out only the current vendor browser session."""
    return _logout(
        request, response, db, application, refresh_token, csrf_cookie, csrf_header, AuthPortal.VENDOR,
    )


def _logout(
    request: Request, response: Response, db: Session, application: IdentityApplication,
    refresh_token: str | None, csrf_cookie: str | None, csrf_header: str | None, portal: AuthPortal,
    *, super_admin: bool = False,
) -> MessageResponse:
    _require_cookie_csrf(request, csrf_cookie, csrf_header)
    if refresh_token is not None:
        application.sessions.revoke_by_refresh_token(refresh_token, portal=portal)
    db.commit()
    _clear_session_cookies(response, portal, super_admin=super_admin)
    return MessageResponse(message="Signed out.")


def require_session_portal(application: IdentityApplication, context: AuthContext, portal: AuthPortal) -> None:
    """Keep session controls on the account's own portal."""
    account = application.accounts.get_by_id(context.user_id)
    if account is None or account.portal != portal:
        raise HTTPException(403, "Use your account's sign-in portal to manage sessions.")


def _session_portal_dependency(portal: AuthPortal) -> Callable[..., None]:
    def authorize(
        context: Annotated[AuthContext, Depends(get_auth_context)],
        application: Annotated[IdentityApplication, Depends(get_identity_application)],
    ) -> None:
        require_session_portal(application, context, portal)
    return authorize


_customer_session_access = Depends(_session_portal_dependency(AuthPortal.CUSTOMER))


@router.get("/sessions", response_model=list[SessionResponse], dependencies=[_customer_session_access])
def list_sessions(
    context: Annotated[AuthContext, Depends(get_auth_context)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> list[SessionResponse]:
    """List safe metadata for sessions owned by the current account."""
    return [
        SessionResponse(
            session_id=row.session_id,
            device_id=row.device_id,
            device_name=row.device_name,
            issued_at=row.issued_at,
            last_used_at=row.last_used_at,
            expires_at=row.expires_at,
            is_current=row.session_id == context.session_id,
        )
        for row in application.sessions.list_owned(context.user_id)
    ]


@router.delete("/sessions/{session_id}", response_model=MessageResponse, dependencies=[_customer_session_access])
def revoke_session(
    session_id: UUID,
    context: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> MessageResponse:
    """Revoke one session owned by the current account."""
    try:
        application.sessions.revoke_owned(context.user_id, session_id)
        db.commit()
        return MessageResponse(message="Session revoked.")
    except SessionError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail="Session is unavailable.") from exc


@router.post("/sessions/revoke-all", response_model=MessageResponse, dependencies=[_customer_session_access])
def revoke_all_sessions(
    payload: RevokeAllRequest,
    response: Response,
    context: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[Session, Depends(get_db)],
    application: Annotated[IdentityApplication, Depends(get_identity_application)],
) -> MessageResponse:
    """Revoke owned sessions. If keeping the current session, refresh its access token afterward."""
    return _revoke_all_sessions(payload, response, context, db, application)


def _revoke_all_sessions(
    payload: RevokeAllRequest, response: Response, context: AuthContext,
    db: Session, application: IdentityApplication, *, super_admin: bool = False,
) -> MessageResponse:
    portal = application.sessions.revoke_all(
        context.user_id,
        current_session_id=context.session_id,
        keep_current=payload.keep_current,
    )
    db.commit()
    if not payload.keep_current:
        _clear_session_cookies(response, portal, super_admin=super_admin)
    return MessageResponse(message="Sessions revoked.")


def register_session_routes(
    target: APIRouter, prefix: str, authorize: Callable[..., object], *, super_admin: bool = False,
    include_in_schema: bool = True,
) -> None:
    """Expose the same account-owned session operations in another portal."""
    dependencies = [Depends(authorize)]
    target.add_api_route(
        f"{prefix}/sessions", list_sessions, methods=["GET"],
        response_model=list[SessionResponse], dependencies=dependencies,
        include_in_schema=include_in_schema,
    )
    target.add_api_route(
        f"{prefix}/sessions/{{session_id}}", revoke_session, methods=["DELETE"],
        response_model=MessageResponse, dependencies=dependencies,
        include_in_schema=include_in_schema,
    )
    def revoke_portal_sessions(
        payload: RevokeAllRequest, response: Response,
        context: Annotated[AuthContext, Depends(get_auth_context)],
        db: Annotated[Session, Depends(get_db)],
        application: Annotated[IdentityApplication, Depends(get_identity_application)],
    ) -> MessageResponse:
        """Revoke owned sessions. If keeping the current session, refresh its access token afterward."""
        return _revoke_all_sessions(payload, response, context, db, application, super_admin=super_admin)
    target.add_api_route(
        f"{prefix}/sessions/revoke-all", revoke_portal_sessions, methods=["POST"],
        response_model=MessageResponse, dependencies=dependencies, summary="Revoke all sessions",
        include_in_schema=include_in_schema,
    )


register_session_routes(vendor_auth_router, "", _session_portal_dependency(AuthPortal.VENDOR))


def _verify_otp_by_purpose(
    payload: OtpVerifyRequest | VendorOtpVerifyRequest,
    application: IdentityApplication,
    access_token: str | None,
    portal: AuthPortal,
) -> str | None:
    if payload.purpose == OtpPurpose.REGISTER:
        application.registration.verify_registration(
            payload.challenge_id,
            payload.code,
            portal=portal,
        )
        return None
    if payload.purpose == OtpPurpose.RESET:
        return application.recovery.verify(
            otp_id=payload.challenge_id,
            code=payload.code,
            correlation_id=uuid4(),
            portal=portal,
        )
    if not isinstance(payload, OtpVerifyRequest) or payload.purpose == OtpPurpose.LOGIN:
        raise OtpError("OTP purpose is unavailable.")
    if access_token is None:
        raise TokenError("Authorization is required for this OTP purpose.")
    if payload.purpose == OtpPurpose.STEP_UP:
        if payload.action_class is None:
            raise OtpError("Provide the action_class sent when requesting the step-up code.")
        context = application.authenticate(
            access_token,
            uuid4(),
        )
        return application.verify_step_up(
            context=context,
            otp_id=payload.challenge_id,
            code=payload.code,
            action_class=payload.action_class,
        )
    if payload.purpose == OtpPurpose.DATA_EXPORT:
        return application.verify_data_export(
            context=application.authenticate(
                access_token,
                uuid4(),
            ),
            otp_id=payload.challenge_id,
            code=payload.code,
        )
    if payload.purpose in {OtpPurpose.VERIFY_EMAIL, OtpPurpose.VERIFY_PHONE}:
        return application.verify_identifier_change(
            context=application.authenticate(
                access_token,
                uuid4(),
            ),
            otp_id=payload.challenge_id,
            code=payload.code,
            purpose=OtpPurpose(payload.purpose),
        )
    raise OtpError("OTP purpose is unavailable.")


def _cookie_scope(portal: AuthPortal, *, super_admin: bool = False) -> tuple[str, str, str]:
    if super_admin:
        return (
            f"{settings.AUTH_COOKIE_NAME}_super_admin", f"{settings.AUTH_CSRF_COOKIE_NAME}_super_admin",
            "/api/v1/admin/super-admin",
        )
    if portal == AuthPortal.VENDOR:
        return _VENDOR_REFRESH_COOKIE, _VENDOR_CSRF_COOKIE, "/api/v1/vendor"
    if portal == AuthPortal.STAFF:
        return (
            f"{settings.AUTH_COOKIE_NAME}_staff", f"{settings.AUTH_CSRF_COOKIE_NAME}_staff",
            "/api/v1/admin/country-team",
        )
    return settings.AUTH_COOKIE_NAME, settings.AUTH_CSRF_COOKIE_NAME, "/api/v1/auth"


def _set_session_cookies(
    response: Response, pair: TokenPair, portal: AuthPortal, *, super_admin: bool = False,
) -> str:
    csrf_token = secrets.token_urlsafe(32)
    refresh_name, csrf_name, path = _cookie_scope(portal, super_admin=super_admin)
    common = {
        "secure": settings.AUTH_COOKIE_SECURE,
        "samesite": settings.AUTH_COOKIE_SAMESITE,
        "max_age": settings.REFRESH_TOKEN_TTL_SECONDS,
    }
    for cookie_path in _session_cookie_paths(portal, path):
        response.set_cookie(refresh_name, pair.refresh_token, httponly=True, path=cookie_path, **common)
        response.set_cookie(csrf_name, csrf_token, httponly=False, path=cookie_path, **common)
    return csrf_token


def _clear_session_cookies(response: Response, portal: AuthPortal, *, super_admin: bool = False) -> None:
    refresh_name, csrf_name, path = _cookie_scope(portal, super_admin=super_admin)
    for cookie_path in _session_cookie_paths(portal, path):
        response.delete_cookie(refresh_name, path=cookie_path)
        response.delete_cookie(csrf_name, path=cookie_path)


def _session_cookie_paths(portal: AuthPortal, canonical_path: str) -> tuple[str, ...]:
    # Keep the older staff paths usable without widening cookie scope to all admin APIs.
    if portal == AuthPortal.STAFF:
        return canonical_path, "/api/v1/admin/country-staff", "/api/v1/admin/country-admin"
    return (canonical_path,)


def _require_cookie_csrf(
    request: Request,
    csrf_cookie: str | None,
    csrf_header: str | None,
) -> None:
    allowed_origins = {settings.FRONTEND_URL, *settings.CORS_ORIGINS}
    if request.headers.get("origin") not in allowed_origins:
        raise HTTPException(status_code=403, detail="Request origin is invalid.")
    if (
        csrf_cookie is None
        or csrf_header is None
        or not secrets.compare_digest(csrf_cookie, csrf_header)
    ):
        raise HTTPException(status_code=403, detail="CSRF validation failed.")


def _auth_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication failed. Check your credentials or sign in again.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _request_error(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)


def _rate_limit_error(error: RateLimitExceeded) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many authentication attempts.",
        headers={"Retry-After": str(error.retry_after_seconds)},
    )
