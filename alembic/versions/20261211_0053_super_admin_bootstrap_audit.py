"""Persist offline global administrator bootstrap audit records."""

from alembic import op

revision = "20261211_0053"
down_revision = "20261211_0052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create an audit table accessible only through privileged database roles."""
    op.execute("""
        CREATE TABLE iam.super_admin_bootstrap_event (
            assignment_id uuid PRIMARY KEY REFERENCES iam.user_role_assignment(assignment_id),
            correlation_id uuid NOT NULL UNIQUE,
            action varchar(100) NOT NULL,
            approval_reference varchar(200) NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def downgrade() -> None:
    """Refuse to erase recorded privileged bootstrap events."""
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM iam.super_admin_bootstrap_event) THEN
                RAISE EXCEPTION 'Cannot remove recorded Super Admin bootstrap events';
            END IF;
        END $$
    """)
    op.drop_table("super_admin_bootstrap_event", schema="iam")
