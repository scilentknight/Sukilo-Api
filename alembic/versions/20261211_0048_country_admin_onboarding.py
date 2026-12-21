"""Persist Country Admin invitations, private evidence, and review decisions."""

from alembic import op

revision = "20261211_0048"
down_revision = "20261207_0047"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the administration onboarding records and staff identity scope."""
    op.execute("ALTER TABLE iam.user_account DROP CONSTRAINT ck_user_account_portal")
    op.execute("""
        ALTER TABLE iam.user_account ADD CONSTRAINT ck_user_account_portal
        CHECK (portal IN ('customer', 'vendor', 'staff'))
    """)
    op.execute("""
        CREATE TABLE iam.country_admin_application (
            application_id uuid PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES iam.user_account(user_id),
            country_id uuid NOT NULL REFERENCES market.country(country_id),
            policy_id uuid NOT NULL REFERENCES market.country_policy(country_policy_id),
            policy_snapshot jsonb NOT NULL,
            status varchar(24) NOT NULL CHECK (status IN
                ('INVITED','DRAFT','SUBMITTED','CORRECTIONS_REQUIRED','APPROVED','REJECTED')),
            invitation_digest varchar(128),
            invitation_expires_at timestamptz NOT NULL,
            session_digest varchar(128),
            session_expires_at timestamptz,
            submission_revision integer NOT NULL DEFAULT 0 CHECK (submission_revision >= 0),
            invited_by uuid NOT NULL REFERENCES iam.user_account(user_id),
            created_at timestamptz NOT NULL,
            updated_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE INDEX ix_country_admin_application_queue
        ON iam.country_admin_application (country_id, status, created_at, application_id)
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_country_admin_current_application
        ON iam.country_admin_application (user_id) WHERE status <> 'REJECTED'
    """)
    op.execute("""
        CREATE TABLE iam.country_admin_evidence (
            document_id uuid PRIMARY KEY,
            application_id uuid NOT NULL REFERENCES iam.country_admin_application(application_id)
                ON DELETE CASCADE,
            code varchar(48) NOT NULL,
            revision integer NOT NULL CHECK (revision > 0),
            media_type varchar(32) NOT NULL,
            ciphertext bytea NOT NULL,
            number_ciphertext bytea,
            expires_on date,
            uploaded_at timestamptz NOT NULL,
            UNIQUE (application_id, revision, code)
        )
    """)
    op.execute("""
        CREATE TABLE iam.country_admin_decision (
            decision_id uuid PRIMARY KEY,
            application_id uuid NOT NULL REFERENCES iam.country_admin_application(application_id)
                ON DELETE CASCADE,
            revision integer NOT NULL CHECK (revision > 0),
            decision varchar(24) NOT NULL CHECK (decision IN
                ('APPROVED','CORRECTIONS_REQUIRED','REJECTED')),
            reason varchar(1000),
            decided_by uuid NOT NULL REFERENCES iam.user_account(user_id),
            decided_at timestamptz NOT NULL,
            UNIQUE (application_id, revision)
        )
    """)
    op.execute("""
        GRANT SELECT, INSERT, UPDATE ON iam.country_admin_application TO sukilo_runtime;
        GRANT SELECT, INSERT, UPDATE ON iam.country_admin_evidence TO sukilo_runtime;
        GRANT SELECT, INSERT ON iam.country_admin_decision TO sukilo_runtime
    """)
    op.execute("""
        GRANT USAGE ON SCHEMA catalog TO sukilo_runtime;
        GRANT SELECT (country_id, onboarding_status) ON vendor.vendor_country TO sukilo_runtime;
        GRANT SELECT (country_id, enabled) ON catalog.category_country TO sukilo_runtime;
        GRANT SELECT (country_id, publication_status) ON catalog.offer_country TO sukilo_runtime
    """)


def downgrade() -> None:
    """Remove onboarding records; refuse to discard created staff identities."""
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM iam.user_account WHERE portal = 'staff') THEN
                RAISE EXCEPTION 'Cannot downgrade with Country Admin staff accounts';
            END IF;
        END $$
    """)
    op.execute("DROP TABLE iam.country_admin_decision, iam.country_admin_evidence, iam.country_admin_application")
    op.execute("""
        REVOKE SELECT (country_id, onboarding_status) ON vendor.vendor_country FROM sukilo_runtime;
        REVOKE SELECT (country_id, enabled) ON catalog.category_country FROM sukilo_runtime;
        REVOKE SELECT (country_id, publication_status) ON catalog.offer_country FROM sukilo_runtime;
        REVOKE USAGE ON SCHEMA catalog FROM sukilo_runtime
    """)
    op.execute("ALTER TABLE iam.user_account DROP CONSTRAINT ck_user_account_portal")
    op.execute("""
        ALTER TABLE iam.user_account ADD CONSTRAINT ck_user_account_portal
        CHECK (portal IN ('customer', 'vendor'))
    """)
