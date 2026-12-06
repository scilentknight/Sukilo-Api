"""Persist short-lived, single-use customer sign-in challenges."""

from datetime import datetime

from sqlalchemy import DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class SocialChallenge(Base):
    """Keep only digests of the sign-in secret and provider nonce."""

    __tablename__ = "social_challenge"
    __table_args__ = (
        Index("ix_social_challenge_expires_at", "expires_at"),
        {"schema": "iam"},
    )

    token_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    nonce_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
