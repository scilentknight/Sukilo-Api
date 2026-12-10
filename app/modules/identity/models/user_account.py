"""Define accounts scoped to the customer or seller portal."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.modules.identity.types import AccountStatus, AuthPortal

if TYPE_CHECKING:
    from app.modules.identity.models.auth_identity import AuthIdentity


class UserAccount(Base):
    """Store an independent identity usable across countries in one portal."""

    __tablename__ = "user_account"
    __table_args__ = (
        CheckConstraint(
            "portal IN ('customer', 'vendor', 'staff')", name="ck_user_account_portal",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'ACTIVE', 'SUSPENDED', 'CLOSED')",
            name="ck_user_account_status",
        ),
        Index(
            "uq_user_account_email_present",
            "portal",
            "email",
            unique=True,
            postgresql_where=text("email IS NOT NULL"),
        ),
        Index(
            "uq_user_account_phone_present",
            "portal",
            "phone_e164",
            unique=True,
            postgresql_where=text("phone_e164 IS NOT NULL"),
        ),
        Index("ix_user_account_status", "status"),
        {"schema": "iam"},
    )

    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
    )
    portal: Mapped[AuthPortal] = mapped_column(
        Enum(
            AuthPortal, native_enum=False, create_constraint=False, validate_strings=True,
            values_callable=lambda members: [member.value for member in members], length=16,
        ),
        nullable=False, default=AuthPortal.CUSTOMER, server_default=AuthPortal.CUSTOMER.value,
    )
    email: Mapped[str | None] = mapped_column(CITEXT(), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    phone_e164: Mapped[str | None] = mapped_column(String(24), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(Text(), nullable=True)
    registration_otp_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    registration_otp_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_otp_locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registration_otp_failures: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"),
    )
    registration_locale_code: Mapped[str | None] = mapped_column(String(32))
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    phone_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    status: Mapped[AccountStatus] = mapped_column(
        Enum(
            AccountStatus,
            name="account_status",
            native_enum=False,
            create_constraint=False,
            validate_strings=True,
            values_callable=lambda members: [member.value for member in members],
            length=24,
        ),
        nullable=False,
        default=AccountStatus.PENDING,
        server_default=AccountStatus.PENDING.value,
    )
    auth_version: Mapped[int] = mapped_column(
        Integer(),
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=text("now()"),
    )
    version: Mapped[int] = mapped_column(
        Integer(),
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    auth_identities: Mapped[list[AuthIdentity]] = relationship(
        back_populates="user",
        cascade="save-update, merge",
    )

    @property
    def full_name(self) -> str | None:
        """Return the available name parts without inventing legacy data."""
        return " ".join(part for part in (self.first_name, self.last_name) if part) or None

    def __repr__(self) -> str:
        """Return a representation that excludes credentials and PII."""
        return (
            f"UserAccount(user_id={self.user_id!r}, "
            f"status={self.status!r})"
        )
