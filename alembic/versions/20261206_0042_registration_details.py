"""Persist signup names and registration OTP state."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261206_0042"
down_revision = "20261028_0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep legacy names nullable and initialize the OTP failure counter."""
    for column in (
        sa.Column("first_name", sa.String(100)),
        sa.Column("last_name", sa.String(100)),
        sa.Column("registration_otp_id", postgresql.UUID(as_uuid=True)),
        sa.Column("registration_otp_sent_at", sa.DateTime(timezone=True)),
        sa.Column("registration_otp_locked_until", sa.DateTime(timezone=True)),
        sa.Column("registration_otp_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("registration_locale_code", sa.String(32)),
    ):
        op.add_column("user_account", column, schema="iam")


def downgrade() -> None:
    """Remove name and registration OTP state columns."""
    for name in (
        "registration_locale_code", "registration_otp_failures",
        "registration_otp_locked_until", "registration_otp_sent_at",
        "registration_otp_id", "last_name", "first_name",
    ):
        op.drop_column("user_account", name, schema="iam")
