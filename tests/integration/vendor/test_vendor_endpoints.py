"""Test seller HTTP responses hide document storage keys."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.endpoints.vendor_applications import router
from app.core.auth_context import AuthContext
from app.core.database import get_db
from app.modules.access.dependencies import require_authenticated
from app.modules.vendor.applications import DocumentView
from app.modules.vendor.dependencies import get_application_service
from app.modules.vendor.types import DocumentType, VerificationStatus

NOW = datetime(2026, 10, 28, tzinfo=UTC)


class ApplicationService:
    """Return a document view with no storage key."""

    def add_document(self, actor: AuthContext, vendor_country_id, **kwargs: object) -> DocumentView:
        """Return public document metadata."""
        del actor, vendor_country_id, kwargs
        return DocumentView(uuid4(), DocumentType.REGISTRATION, VerificationStatus.PENDING)

    def get_document(self, actor: AuthContext, vendor_country_id, vendor_document_id) -> DocumentView:
        """Hide the requested document."""
        del actor, vendor_country_id, vendor_document_id
        from app.modules.vendor.errors import VendorServiceError
        raise VendorServiceError(404, "Document is unavailable.")


@pytest.mark.parametrize(("content", "media_type", "extension"), [
    (b"%PDF-1.7\nsynthetic document", "application/pdf", "pdf"),
    (b"\x89PNG\r\n\x1a\nsynthetic image", "image/png", "png"),
    (b"\xff\xd8\xff\xe0synthetic image", "image/jpeg", "jpg"),
    (b"<html>not a supported document</html>", "application/octet-stream", "bin"),
])
def test_document_download_uses_a_safe_extension(content: bytes, media_type: str, extension: str) -> None:
    """Preserve the stored bytes and send a filename matching the detected format."""
    client = _client()
    class DownloadService:
        """Return synthetic bytes after resolving the requested document."""
        def download_document(self, actor: AuthContext, application_id: UUID, document_id: UUID) -> bytes:
            """Supply the document payload for the download response."""
            del actor, application_id, document_id
            return content
    client.app.dependency_overrides[get_application_service] = DownloadService
    document_id = uuid4()
    response = client.get(f"/api/v1/vendor/applications/{uuid4()}/documents/{document_id}/content")
    assert response.status_code == 200
    assert response.content == content
    assert response.headers["Content-Type"] == media_type
    assert response.headers["Content-Disposition"] == f'attachment; filename="seller-document-{document_id}.{extension}"'
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def _client() -> TestClient:
    """Build a client with the application route and a fake service."""
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[require_authenticated] = lambda: AuthContext(
        uuid4(),
        uuid4(),
        1,
        ("password",),
        NOW,
        uuid4(),
    )
    app.dependency_overrides[get_db] = lambda: type(
        "Database",
        (),
        {"commit": lambda self: None, "rollback": lambda self: None},
    )()
    app.dependency_overrides[get_application_service] = lambda: ApplicationService()
    return TestClient(app)


def test_document_response_omits_storage_key() -> None:
    """Omit storage_key from the document creation response."""
    response = _client().post(
        f"/api/v1/vendor/applications/{uuid4()}/documents",
        data={"document_type": "REGISTRATION", "document_number": "REG-SECRET"},
        files={"file": ("certificate.pdf", b"certificate", "application/pdf")},
    )
    assert response.status_code == 201
    assert "storage_key" not in response.json()
    assert "REG-SECRET" not in response.text


def test_seller_document_upload_rejects_json() -> None:
    """Direct callers to multipart instead of accepting legacy JSON."""
    response = _client().post(
        f"/api/v1/vendor/applications/{uuid4()}/documents",
        json={"document_type": "REGISTRATION"},
    )
    assert response.status_code == 415
    assert response.json()["detail"] == "Send the file as multipart/form-data."


@pytest.mark.parametrize(
    ("fields", "file", "invalid_field"), [
        ({"document_type": "REGISTRATION"}, ("", b"", "application/pdf"), "file"),
        ({"document_type": "REGISTRATION"}, ("test.pdf", b"", "application/pdf"), "file"),
        ({"document_type": "unknown"}, ("test.pdf", b"evidence", "application/pdf"), "document_type"),
        (
            {"document_type": "REGISTRATION", "expires_at": "2027-01-01"},
            ("test.pdf", b"evidence", "application/pdf"),
            "expires_at",
        ),
    ],
)
def test_multipart_validation_identifies_the_field(
    fields: dict[str, str], file: tuple[str, bytes, str], invalid_field: str,
) -> None:
    """Report the specific invalid field without reflecting private upload bytes."""
    response = _client().post(
        f"/api/v1/vendor/applications/{uuid4()}/documents",
        data=fields, files={"file": file},
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", invalid_field]
    assert "evidence" not in response.text


@pytest.mark.parametrize(("extra_bytes", "status_code"), [(0, 201), (1, 413)])
def test_multipart_enforces_the_ten_mib_limit(extra_bytes: int, status_code: int) -> None:
    """Apply the exact file limit without counting the multipart envelope."""
    response = _client().post(
        f"/api/v1/vendor/applications/{uuid4()}/documents",
        data={"document_type": "REGISTRATION"},
        files={"file": ("large.pdf", b"a" * (10 * 1024 * 1024 + extra_bytes), "application/pdf")},
    )
    assert response.status_code == status_code


def test_guessed_document_route_returns_not_found() -> None:
    """Return 404 when the document service hides the identifier."""
    response = _client().get(f"/api/v1/vendor/applications/{uuid4()}/documents/{uuid4()}")
    assert response.status_code == 404
