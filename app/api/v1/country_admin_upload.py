"""Parse bounded multipart uploads for private Country Admin evidence."""

from collections.abc import AsyncIterator
from datetime import date
from typing import Annotated, Any

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, StringConstraints, ValidationError
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.modules.admin.onboarding_evidence import MAX_EVIDENCE_BYTES, EvidenceUpload
from app.modules.admin.onboarding_policy import DocumentCode


class EvidenceFields(BaseModel):
    """Validate metadata posted alongside one private document upload."""

    document_code: DocumentCode = Field(description="Accepted document code from the application's checklist.")
    expires_on: date | None = Field(default=None, description="Expiry date (YYYY-MM-DD), if printed on the document.")
    document_number: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f\x7f]+$")
    ] | None = Field(default=None, repr=False, description="Send only when the checklist requires it.")


class _UploadTooLarge(MultiPartException):
    """Report a bounded upload before its contents are fully buffered."""


async def parse_country_admin_upload(request: Request) -> EvidenceUpload:
    """Read one bounded file and validate its multipart metadata."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "multipart/form-data":
        raise HTTPException(415, "Send the file as multipart/form-data.")
    try:
        form = await MultiPartParser(
            request.headers, _limit_body(request), max_files=1, max_fields=3, max_part_size=8192,
        ).parse()
    except _UploadTooLarge:
        raise _too_large() from None
    except MultiPartException:
        raise HTTPException(400, "Send one file and its document fields as multipart/form-data.") from None
    try:
        return await _read_evidence(form)
    finally:
        await form.close()


def country_admin_upload_openapi() -> dict[str, Any]:
    """Render a file picker, policy code, and optional metadata in Swagger."""
    schema = EvidenceFields.model_json_schema()
    schema["properties"] = {
        "file": {
            "type": "string", "format": "binary", "description": "One PDF, JPEG, or PNG, up to 10 MiB.",
        },
        **schema["properties"],
    }
    schema["required"].insert(0, "file")
    return {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": schema}}}}


async def _limit_body(request: Request) -> AsyncIterator[bytes]:
    sent = 0
    async for chunk in request.stream():
        sent += len(chunk)
        if sent > MAX_EVIDENCE_BYTES + 64 * 1024:
            raise _UploadTooLarge("Document files must be no larger than 10 MiB.")
        yield chunk


async def _read_evidence(form: FormData) -> EvidenceUpload:
    file = form.get("file")
    if not isinstance(file, UploadFile) or not file.filename:
        raise RequestValidationError([{"loc": ("body", "file"), "type": "missing", "msg": "Select a file."}])
    fields = EvidenceFields.model_fields
    if any(key not in {"file", *fields} or len(form.getlist(key)) != 1 for key in form):
        raise HTTPException(422, "Send each supported document field only once.")
    try:
        metadata = EvidenceFields.model_validate({name: form[name] for name in fields if form.get(name) not in (None, "")})
    except ValidationError as exc:
        raise RequestValidationError([
            {**error, "loc": ("body", *error["loc"])}
            for error in exc.errors(include_input=False, include_context=False, include_url=False)
        ]) from None
    if file.size and file.size > MAX_EVIDENCE_BYTES:
        raise _too_large()
    content = await file.read(MAX_EVIDENCE_BYTES + 1)
    return EvidenceUpload(
        metadata.document_code, content, (file.content_type or "").split(";", 1)[0],
        metadata.expires_on, metadata.document_number,
    )


def _too_large() -> HTTPException:
    return HTTPException(413, "Document files must be no larger than 10 MiB.")
