"""Keep sensitive request values out of validation responses."""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse

_FORMAT_HINTS = {
    "challenge_id": "Copy challenge_id from the latest matching 202 response.",
    "challenge_token": "Copy challenge_token from the matching social sign-in challenge response.",
    "id_token": "Send the ID token returned by the Google or Apple sign-in SDK.",
    "country_code": "Use a two-letter market code such as NP or AE, not country_id.",
    "phone_e164": "Use + followed by the dialing code and number, e.g. +9779801234567.",
    "identifier": "Enter your registered email address or a verified phone with its dialing code.",
    "grant": "Copy the full grant returned by the verification step, not the OTP or challenge ID.",
}
_OTP_CODE_HINT = 'Enter the six-digit OTP in quotation marks, for example "042681".'


class RequestFieldError(BaseModel):
    """Describe the exact location and correction for a request error."""

    loc: list[str | int] = Field(description="Location, followed by the field name or array index.")
    msg: str = Field(description="Readable explanation of how to correct the input.")
    type: str = Field(description="Machine-readable validation error type.")


class RequestErrorResponse(BaseModel):
    """Describe invalid input or a rejected business rule."""

    detail: list[RequestFieldError] | str | dict[str, Any] = Field(
        description="A message, a business error object, or a list of field validation errors.",
    )


VALIDATION_RESPONSES = {
    422: {
        "model": RequestErrorResponse,
        "description": (
            "For field errors, check `detail[].loc` and `detail[].msg`. "
            "A business rule may return a message or an error code with a message."
        ),
    },
}


def missing_field_message(field: str) -> str:
    """Return the public validation message for a missing field."""
    hint = _FORMAT_HINTS.get(field)
    if hint:
        return f"This field is required. {hint}"
    return "This field is required."


async def explain_request_validation(
    request: Request, exc: RequestValidationError,
) -> JSONResponse:
    """Return actionable field errors without echoing submitted data."""
    verify_otp = request.url.path.endswith("/otp/verify")
    details = [
        {"loc": list(error["loc"]), "msg": _validation_message(error, verify_otp), "type": error["type"]}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": details})


def _validation_message(error: dict[str, Any], verify_otp: bool) -> str:
    kind = error["type"]
    field = error["loc"][-1] if error["loc"] else None
    if kind == "json_invalid":
        return "Send valid JSON. Check quotation marks, commas, and brackets."
    if verify_otp and field == "code" and kind in {
        "missing", "string_type", "string_pattern_mismatch",
    }:
        return _OTP_CODE_HINT
    if kind == "missing":
        return missing_field_message(field) if isinstance(field, str) else "This field is required."
    if kind in {
        "string_type", "string_pattern_mismatch", "string_too_short", "string_too_long",
    } and field in _FORMAT_HINTS:
        return _FORMAT_HINTS[field]
    if kind in {"uuid_type", "uuid_parsing", "uuid_version"}:
        return _FORMAT_HINTS.get(field, "Enter a valid UUID. Use the full ID, including hyphens.")
    if kind in {"int_parsing", "int_type", "int_from_float"}:
        return "Enter a whole number, such as 1."
    if kind in {"bool_type", "bool_parsing"}:
        return "Enter true or false without quotation marks in JSON."
    if kind == "value_error" and isinstance(field, str) and field.endswith("email"):
        return "Enter a valid email address, such as buyer@example.com."
    if kind in {"enum", "literal_error"}:
        return f"Choose an allowed value: {error['ctx']['expected']}."
    if kind == "string_too_short":
        return f"Enter at least {error['ctx']['min_length']} characters."
    if kind == "string_too_long":
        return f"Enter no more than {error['ctx']['max_length']} characters."
    if kind == "string_pattern_mismatch":
        return "Use the format shown for this field in the API schema."
    if kind == "string_type":
        return "Enter text in quotation marks."
    if kind == "extra_forbidden":
        return "Remove this field; this endpoint does not accept it."
    return error["msg"].removeprefix("Value error, ")


class PrivateValidationRoute(APIRoute):
    """Return normal validation diagnostics without echoing submitted data."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap request validation to remove the input and raw error context."""
        handle = super().get_route_handler()
        async def handler(request: Request) -> Response:
            """Handle one request without reflecting its body on failure."""
            try:
                return await handle(request)
            except RequestValidationError as exc:
                return await explain_request_validation(request, exc)
        return handler
