"""Persist one-time challenges for customer provider sign-in."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_0046"
down_revision = "20261206_0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the challenge table and grant minimal runtime access."""
    op.create_table(
        "social_challenge",
        sa.Column("token_digest", sa.String(64), primary_key=True),
        sa.Column("nonce_digest", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        schema="iam",
    )
    op.create_index(
        "ix_social_challenge_expires_at", "social_challenge", ["expires_at"], schema="iam",
    )
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sukilo_runtime') THEN
                GRANT SELECT, INSERT, DELETE ON iam.social_challenge TO sukilo_runtime;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    """Remove transient provider challenges without deleting customer accounts."""
    op.drop_table("social_challenge", schema="iam")
