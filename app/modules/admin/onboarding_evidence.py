"""Validate, encrypt, and review private identity evidence for staff appointments."""

from dataclasses import dataclass, field
from datetime import date
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken

from app.modules.admin.onboarding_policy import AdminEvidenceChecklist, AdminEvidenceRequirement
from app.modules.admin.onboarding_repository import AdminEvidence

MAX_EVIDENCE_BYTES = 10 * 1024 * 1024


class OnboardingError(Exception):
    """Carry a safe business error without exposing document data or credentials."""

    def __init__(self, status: int, code: str, message: str) -> None:
        """Store only the public status, code, and message."""
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True, slots=True)
class EvidenceUpload:
    """Hold verified upload fields without logging the document or its number."""

    code: str
    content: bytes = field(repr=False)
    media_type: str
    expires_on: date | None
    document_number: str | None = field(repr=False)


def validate_upload(
    upload: EvidenceUpload, checklist: AdminEvidenceChecklist, today: date,
) -> None:
    """Require a supported document and check its declared media and expiry."""
    accepted = {entry.code: entry for entry in _requirements(checklist)}
    requirement = accepted.get(upload.code)
    if requirement is None:
        raise OnboardingError(422, "ADMIN_DOCUMENT_TYPE_INVALID", "Select a document from your checklist.")
    if requirement.document_number_required and not upload.document_number:
        raise OnboardingError(422, "ADMIN_DOCUMENT_NUMBER_REQUIRED", "Enter the required document number.")
    if not requirement.document_number_required and upload.document_number is not None:
        raise OnboardingError(422, "ADMIN_DOCUMENT_NUMBER_NOT_REQUIRED", "Omit the document number for this type.")
    if upload.expires_on is not None and upload.expires_on < today:
        raise OnboardingError(422, "ADMIN_DOCUMENT_EXPIRED", "Upload a current, unexpired document.")
    if len(upload.content) > MAX_EVIDENCE_BYTES:
        raise OnboardingError(413, "ADMIN_DOCUMENT_TOO_LARGE", "Upload a file no larger than 10 MiB.")
    signatures = {
        "application/pdf": b"%PDF-",
        "image/jpeg": b"\xff\xd8\xff",
        "image/png": b"\x89PNG\r\n\x1a\n",
    }
    signature = signatures.get(upload.media_type)
    if signature is None or not upload.content.startswith(signature):
        raise OnboardingError(415, "ADMIN_DOCUMENT_FORMAT_INVALID", "Upload a PDF, JPEG, or PNG file.")


def check_complete(
    checklist: AdminEvidenceChecklist, documents: list[AdminEvidence], today: date,
) -> None:
    """Require every standalone document and one valid choice in every group."""
    codes = {row.code for row in documents if row.expires_on is None or row.expires_on >= today}
    missing = [entry.label for entry in checklist.documents if entry.code not in codes]
    missing.extend(
        group.label for group in checklist.one_of if not any(item.code in codes for item in group.options)
    )
    if missing:
        raise OnboardingError(409, "ADMIN_EVIDENCE_INCOMPLETE", f"Missing current evidence: {', '.join(missing)}.")


def seal(key: str | None, application_id: UUID, code: str, kind: str, value: bytes) -> bytes:
    """Encrypt evidence with its ownership and purpose bound to the ciphertext."""
    return _cipher(key).encrypt(_prefix(application_id, code, kind) + value)


def open_document(key: str | None, row: AdminEvidence) -> bytes:
    """Read evidence bytes without allowing substitution between records."""
    try:
        value = _cipher(key).decrypt(row.ciphertext)
    except InvalidToken:
        raise _encryption_unavailable() from None
    prefix = _prefix(row.application_id, row.code, "file")
    if not value.startswith(prefix):
        raise _encryption_unavailable()
    return value[len(prefix):]


def _requirements(checklist: AdminEvidenceChecklist) -> list[AdminEvidenceRequirement]:
    return checklist.documents + [item for group in checklist.one_of for item in group.options]


def _prefix(application_id: UUID, code: str, kind: str) -> bytes:
    return f"{application_id}:{code}:{kind}:".encode("ascii")


def _cipher(key: str | None) -> Fernet:
    try:
        return Fernet(key.encode("ascii") if key else b"")
    except ValueError:
        raise _encryption_unavailable() from None


def _encryption_unavailable() -> OnboardingError:
    return OnboardingError(503, "ADMIN_ENCRYPTION_UNAVAILABLE", "Private document storage is unavailable.")
