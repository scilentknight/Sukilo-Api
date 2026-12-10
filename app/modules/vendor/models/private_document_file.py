"""Persist private seller evidence within the application transaction."""

from sqlalchemy import Boolean, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PrivateDocumentFile(Base):
    """Keep uploaded bytes separate from routine document metadata queries."""

    __tablename__ = "private_document_file"
    __table_args__ = {"schema": "vendor"}

    storage_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary(), nullable=False)
    encrypted: Mapped[bool] = mapped_column(Boolean(), nullable=False)


class PrivateStaffProof(Base):
    """Keep replaceable staff evidence separate from seller application files."""

    __tablename__ = "private_staff_proof"
    __table_args__ = {"schema": "vendor"}

    storage_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary(), nullable=False)
    encrypted: Mapped[bool] = mapped_column(Boolean(), nullable=False)
