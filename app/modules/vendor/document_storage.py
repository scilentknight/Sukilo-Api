"""Store seller document bytes in the same transaction as their metadata."""

import secrets

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from app.modules.vendor.errors import VendorServiceError
from app.modules.vendor.models.private_document_file import PrivateDocumentFile, PrivateStaffProof


class DatabaseDocumentStorage:
    """Keep seller evidence durable and encrypt it when a key is configured."""

    def __init__(
        self, db: Session, key: str | None, *, require_encryption: bool,
        file_model: type[PrivateDocumentFile] | type[PrivateStaffProof] = PrivateDocumentFile,
    ) -> None:
        """Bind storage to a request session and its encryption settings."""
        self.db = db
        self.require_encryption = require_encryption
        self._key = key
        self.file_model = file_model

    def put_private(self, content: bytes, media_type: str) -> str:
        """Store immutable bytes and return an opaque key."""
        del media_type
        cipher = self._cipher()
        key = secrets.token_urlsafe(32)
        self.db.add(self.file_model(
            storage_key=key,
            content=cipher.encrypt(content) if cipher else content,
            encrypted=cipher is not None,
        ))
        return key

    def open_private(self, storage_key: str) -> bytes:
        """Read one private file, rejecting unavailable keys or ciphertext."""
        row = self.db.get(self.file_model, storage_key)
        if row is None:
            raise KeyError("Document file is unavailable.")
        if not row.encrypted:
            if self.require_encryption:
                raise VendorServiceError(503, "Document encryption is unavailable.")
            return bytes(row.content)
        cipher = self._cipher()
        if cipher is None:
            raise VendorServiceError(503, "Document encryption is unavailable.")
        try:
            return cipher.decrypt(bytes(row.content))
        except InvalidToken as exc:
            raise VendorServiceError(503, "Document encryption is unavailable.") from exc

    def _cipher(self) -> Fernet | None:
        key = (self._key or "").strip()
        if not key:
            if self.require_encryption:
                raise VendorServiceError(503, "Document encryption is unavailable.")
            return None
        try:
            return Fernet(key.encode("ascii"))
        except ValueError as exc:
            raise VendorServiceError(503, "Document encryption is unavailable.") from exc
