"""Persist Country Admin applications, evidence revisions, and decisions."""

from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, case, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column, undefer

from app.core.database import Base
from app.modules.identity.models import UserAccount


class AdminApplication(Base):
    """Keep a staff appointment and the exact checklist given to the nominee."""

    __tablename__ = "country_admin_application"
    __table_args__ = {"schema": "iam"}

    application_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("iam.user_account.user_id"))
    country_id: Mapped[UUID]
    policy_id: Mapped[UUID]
    policy_snapshot: Mapped[dict[str, object]] = mapped_column(JSONB)
    role_code: Mapped[str]
    status: Mapped[str]
    invitation_digest: Mapped[str | None]
    invitation_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    session_digest: Mapped[str | None]
    session_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submission_revision: Mapped[int] = mapped_column(default=0)
    invited_by: Mapped[UUID] = mapped_column(ForeignKey("iam.user_account.user_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AdminEvidence(Base):
    """Store an encrypted private document within an application revision."""

    __tablename__ = "country_admin_evidence"
    __table_args__ = {"schema": "iam"}

    document_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    application_id: Mapped[UUID] = mapped_column(ForeignKey("iam.country_admin_application.application_id"))
    code: Mapped[str]
    revision: Mapped[int]
    media_type: Mapped[str]
    ciphertext: Mapped[bytes] = mapped_column(deferred=True)
    number_ciphertext: Mapped[bytes | None] = mapped_column(deferred=True)
    expires_on: Mapped[date | None]
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AdminDecision(Base):
    """Record the immutable outcome and reviewer for a submitted revision."""

    __tablename__ = "country_admin_decision"
    __table_args__ = {"schema": "iam"}

    decision_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    application_id: Mapped[UUID] = mapped_column(ForeignKey("iam.country_admin_application.application_id"))
    revision: Mapped[int]
    decision: Mapped[str]
    reason: Mapped[str | None]
    decided_by: Mapped[UUID] = mapped_column(ForeignKey("iam.user_account.user_id"))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OnboardingRepository:
    """Read or stage appointment records within the caller's transaction."""

    def __init__(self, db: Session) -> None:
        """Bind the repository to the request session."""
        self.db = db

    def application(self, application_id: UUID, *, lock: bool = False) -> AdminApplication | None:
        """Find an application by ID and optionally serialize changes to it."""
        query = select(AdminApplication).where(AdminApplication.application_id == application_id)
        return self.db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)

    def for_user(self, user_id: UUID) -> AdminApplication | None:
        """Lock the current application, falling back to the last rejection."""
        return self.db.scalar(select(AdminApplication).where(
            AdminApplication.user_id == user_id,
        ).order_by(
            case((AdminApplication.status == "REJECTED", 1), else_=0),
            AdminApplication.created_at.desc(), AdminApplication.application_id,
        ).limit(1).with_for_update())

    def account_auth_version(self, user_id: UUID) -> int | None:
        """Read the current credential version without using the ORM identity cache."""
        return self.db.scalar(select(UserAccount.auth_version).where(UserAccount.user_id == user_id))

    def evidence_for_code(self, application_id: UUID, code: str, revision: int) -> AdminEvidence | None:
        """Find a same-revision draft document for replacement."""
        return self.db.scalar(select(AdminEvidence).where(
            AdminEvidence.application_id == application_id,
            AdminEvidence.code == code,
            AdminEvidence.revision == revision,
        ))

    def list_applications(
        self, role_code: str | None, country_id: UUID | None, status: str | None, limit: int, offset: int,
    ) -> list[AdminApplication]:
        """Return a stable page without loading document blobs."""
        role_filter = (
            AdminApplication.role_code == role_code if role_code is not None
            else AdminApplication.role_code != "COUNTRY_ADMIN"
        )
        query = select(AdminApplication).where(role_filter)
        if country_id is not None:
            query = query.where(AdminApplication.country_id == country_id)
        if status is not None:
            query = query.where(AdminApplication.status == status)
        query = query.order_by(AdminApplication.created_at.desc(), AdminApplication.application_id)
        return list(self.db.scalars(query.offset(offset).limit(limit)))

    def evidence(self, application_id: UUID, revision: int) -> list[AdminEvidence]:
        """Return the latest version of each document visible at a given revision."""
        latest = select(
            AdminEvidence.code, func.max(AdminEvidence.revision).label("revision"),
        ).where(
            AdminEvidence.application_id == application_id, AdminEvidence.revision <= revision,
        ).group_by(AdminEvidence.code).subquery()
        query = select(AdminEvidence).join(latest, (
            (AdminEvidence.code == latest.c.code) & (AdminEvidence.revision == latest.c.revision)
        )).where(AdminEvidence.application_id == application_id).order_by(AdminEvidence.code)
        return list(self.db.scalars(query))

    def document(self, application_id: UUID, document_id: UUID) -> AdminEvidence | None:
        """Load a single private document only when it belongs to the appointment."""
        return self.db.scalar(select(AdminEvidence).where(
            AdminEvidence.application_id == application_id, AdminEvidence.document_id == document_id,
        ).options(undefer(AdminEvidence.ciphertext)))

    def decisions(self, application_id: UUID) -> list[AdminDecision]:
        """Return the append-only review history in submission order."""
        return list(self.db.scalars(select(AdminDecision).where(
            AdminDecision.application_id == application_id,
        ).order_by(AdminDecision.revision)))

    def add(self, row: AdminApplication | AdminEvidence | AdminDecision) -> None:
        """Stage a row for the current transaction."""
        self.db.add(row)
