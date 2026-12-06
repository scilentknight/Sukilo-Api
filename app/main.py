"""Configure the Sukilo FastAPI application."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.responses import JSONResponse

from app.api.reference import configure_swagger
from app.api.v1.openapi import API_TAGS, configure_openapi
from app.api.v1.router import api_router
from app.core.api_routes import explain_request_validation
from app.core.config import settings
from app.core.lifespan import lifespan
from app.modules.identity.rate_limits import RateLimitUnavailable

app = FastAPI(
    title=settings.APP_NAME,
    version="1.0.0",
    description=(
        "API reference for the Sukilo marketplace.\n\n"
        "**Inputs.** Expand an endpoint to see which fields are required, what they do, "
        "their constraints, and their defaults. For JSON requests, use the example as a starting point.\n\n"
        "**Authorization.** Use **Authorize** with the `access_token` from the appropriate login. "
        "Customer and vendor portals share the same Sukilo account.\n\n"
        "**Errors.** Read `detail` in the server response. For field validation errors, "
        "`detail[].loc` identifies the field and `detail[].msg` explains how to fix it."
    ),
    docs_url=None,
    openapi_tags=API_TAGS,
    swagger_ui_parameters={
        "docExpansion": "none",
        "filter": True,
        "displayRequestDuration": True,
    },
    debug=settings.DEBUG,
    lifespan=lifespan,
)
configure_openapi(app)
configure_swagger(app)
app.add_exception_handler(RequestValidationError, explain_request_validation)

# Browser clients send the bearer token, JSON bodies, and the auth-specific
# headers below; refresh/logout also need the HttpOnly refresh cookie, so
# origins must stay an explicit allow-list (never "*") with credentials on.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Idempotency-Key",
        "X-CSRF-Token",
        "X-Step-Up-Grant",
    ],
    expose_headers=["X-Correlation-ID", "Retry-After"],
)

app.include_router(api_router, prefix="/api/v1")

upload_root = Path(settings.UPLOAD_DIR)
upload_root.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=upload_root), name="uploads")


@app.exception_handler(RateLimitUnavailable)
async def handle_unavailable_rate_limiter(
    request: Request, error: RateLimitUnavailable,
) -> JSONResponse:
    """Return a retryable failure without bypassing the rate limit."""
    del request
    return JSONResponse(status_code=503, content={"detail": str(error)})


@app.get("/")
def root():
    return {"message": "Sukilo API is running"}


@app.get("/health")
def health_check():
    return {"status": "healthy"}
