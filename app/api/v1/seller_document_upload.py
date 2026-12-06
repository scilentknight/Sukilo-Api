"""Read and document multipart seller document uploads."""

from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import TypeAdapter, ValidationError
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.modules.vendor.applications import MAX_DOCUMENT_BYTES
from app.modules.vendor.schemas import DocumentUploadMetadata, MediaType

_MAX_MULTIPART_BODY = MAX_DOCUMENT_BYTES + 64 * 1024
_MEDIA_TYPE = TypeAdapter(MediaType)
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class SellerDocumentUpload:
    """Carry validated metadata and uploaded file bytes to the route."""

    metadata: DocumentUploadMetadata
    content: bytes
    media_type: str


async def parse_seller_document_upload(request: Request) -> SellerDocumentUpload:
    """Read one selected file and its document metadata from a multipart form."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "multipart/form-data":
        raise HTTPException(415, "Send the file as multipart/form-data.")
    parser = MultiPartParser(
        request.headers, _limit_multipart_body(request),
        max_files=1, max_fields=len(DocumentUploadMetadata.model_fields), max_part_size=8192,
    )
    try:
        form = await parser.parse()
    except MultiPartException:
        raise HTTPException(400, "Send one file and its document fields as multipart/form-data.") from None
    try:
        return await _read_form_file(form)
    finally:
        await form.close()


async def _limit_multipart_body(request: Request) -> AsyncGenerator[bytes, None]:
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MAX_MULTIPART_BODY:
            raise HTTPException(413, "Document files must be no larger than 10 MiB.")
        yield chunk


async def _read_form_file(form: FormData) -> SellerDocumentUpload:
    file = form.get("file")
    if not isinstance(file, UploadFile) or not file.filename:
        raise _file_error("Select a file to upload.")
    if file.size and file.size > MAX_DOCUMENT_BYTES:
        raise HTTPException(413, "Document files must be no larger than 10 MiB.")
    metadata = _validate(DocumentUploadMetadata.model_validate, {
        key: form[key] for key in DocumentUploadMetadata.model_fields
        if key in form and form[key] != ""
    })
    media_type = _validate(
        _MEDIA_TYPE.validate_python, (file.content_type or "application/octet-stream").split(";", 1)[0],
        field="file",
    )
    content = await file.read(MAX_DOCUMENT_BYTES + 1)
    if not content:
        raise _file_error("Select a file that is not empty.")
    if len(content) > MAX_DOCUMENT_BYTES:
        raise HTTPException(413, "Document files must be no larger than 10 MiB.")
    return SellerDocumentUpload(metadata, content, media_type)


def _validate(validator: Callable[[object], _T], data: object, *, field: str | None = None) -> _T:
    try:
        return validator(data)
    except ValidationError as exc:
        prefix = ("body", field) if field else ("body",)
        raise RequestValidationError([
            {**error, "loc": (*prefix, *error["loc"])}
            for error in exc.errors(include_input=False, include_url=False)
        ]) from None


def _file_error(message: str) -> RequestValidationError:
    return RequestValidationError([{"loc": ("body", "file"), "type": "file_invalid", "msg": message}])


def seller_document_request_body() -> dict[str, Any]:
    """Publish the metadata fields and file picker in OpenAPI."""
    schema = DocumentUploadMetadata.model_json_schema()
    definitions = schema.pop("$defs", {})
    multipart = _inline_refs(schema, definitions)
    multipart["properties"] = {
        "file": {
            "type": "string", "format": "binary", "description": "Select one file up to 10 MiB.",
        },
        **multipart["properties"],
    }
    multipart["required"].insert(0, "file")
    return {"requestBody": {
        "required": True, "content": {"multipart/form-data": {"schema": multipart}},
    }}


def _inline_refs(value: Any, definitions: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        fields = {key: _inline_refs(item, definitions) for key, item in value.items() if key != "$ref"}
        if ref := value.get("$ref"):
            return {**_inline_refs(definitions[ref.rsplit("/", 1)[-1]], definitions), **fields}
        return fields
    if isinstance(value, list):
        return [_inline_refs(item, definitions) for item in value]
    return value
