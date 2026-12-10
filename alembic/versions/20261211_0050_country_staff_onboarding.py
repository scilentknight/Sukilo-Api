"""Support Country Operations appointments alongside Country Admin appointments."""

from alembic import op

revision = "20261211_0050"
down_revision = "20261211_0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Preserve existing appointments and persist the role selected by the workflow."""
    op.execute("""
        ALTER TABLE iam.country_admin_application ADD COLUMN role_code varchar(32)
        NOT NULL DEFAULT 'COUNTRY_ADMIN' CHECK (role_code IN ('COUNTRY_ADMIN', 'COUNTRY_OPERATIONS'))
    """)


def downgrade() -> None:
    """Avoid reclassifying staff appointments as Country Admin appointments."""
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM iam.country_admin_application WHERE role_code = 'COUNTRY_OPERATIONS'
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade with Country Operations appointments';
            END IF;
        END $$
    """)
    op.drop_column("country_admin_application", "role_code", schema="iam")
