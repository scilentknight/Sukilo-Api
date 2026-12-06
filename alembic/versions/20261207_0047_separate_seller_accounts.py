"""Separate portal identities and preserve existing seller ownership."""

import sqlalchemy as sa
from alembic import op

revision = "20261207_0047"
down_revision = "20261206_0046"
branch_labels = None
depends_on = None

_IDENTIFIER_INDEXES = (
    ("uq_user_account_email_present", "email"),
    ("uq_user_account_phone_present", "phone_e164"),
)


def _replace_identifier_indexes(*, scoped: bool) -> None:
    for name, column in _IDENTIFIER_INDEXES:
        op.drop_index(name, table_name="user_account", schema="iam")
        op.create_index(
            name, "user_account", ["portal", column] if scoped else [column],
            unique=True, schema="iam", postgresql_where=sa.column(column).is_not(None),
        )


def _create_seller_identities() -> None:
    op.execute("""
        CREATE TEMP TABLE seller_identity_split ON COMMIT DROP AS
        SELECT account.user_id AS source_id, gen_random_uuid() AS seller_id
        FROM iam.user_account AS account
        JOIN (
            SELECT created_by_user_id AS user_id FROM vendor.vendor
            UNION SELECT user_id FROM vendor.vendor_member
            UNION SELECT user_id FROM vendor.vendor_invitation
                WHERE accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now()
            UNION SELECT user_id FROM iam.user_role_assignment
                WHERE vendor_id IS NOT NULL AND revoked_at IS NULL
            UNION SELECT user_id FROM iam.otp_challenge
                WHERE purpose = 'VENDOR_REGISTER' AND verified_at IS NOT NULL
        ) AS sellers USING (user_id)
        WHERE account.status IN ('ACTIVE', 'SUSPENDED')
    """)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM seller_identity_split AS split
                JOIN iam.user_account AS source ON source.user_id = split.source_id
                WHERE source.status = 'ACTIVE'
                AND (source.email IS NULL OR source.email_verified_at IS NULL)
            ) THEN
                RAISE EXCEPTION
                    'Seller account split requires a verified recovery email for each active legacy seller.';
            END IF;
        END $$;
    """)
    op.execute("""
        INSERT INTO iam.user_account (
            user_id, portal, email, first_name, last_name, phone_e164,
            email_verified_at, phone_verified_at, status
        )
        SELECT split.seller_id, 'vendor', account.email, account.first_name,
            account.last_name, account.phone_e164, account.email_verified_at,
            account.phone_verified_at, account.status
        FROM seller_identity_split AS split
        JOIN iam.user_account AS account ON account.user_id = split.source_id
    """)
    op.execute("""
        INSERT INTO iam.auth_identity (auth_identity_id, user_id, provider, provider_subject)
        SELECT gen_random_uuid(), seller_id, 'LOCAL', seller_id::text
        FROM seller_identity_split
    """)


def _transfer_seller_access() -> None:
    op.execute("""
        UPDATE vendor.vendor AS organization SET created_by_user_id = split.seller_id
        FROM seller_identity_split AS split WHERE organization.created_by_user_id = split.source_id
    """)
    op.execute("""
        UPDATE vendor.vendor_member AS member SET user_id = split.seller_id
        FROM seller_identity_split AS split WHERE member.user_id = split.source_id
    """)
    op.execute("""
        UPDATE vendor.vendor_invitation AS invitation SET user_id = split.seller_id
        FROM seller_identity_split AS split WHERE invitation.user_id = split.source_id
    """)
    op.execute("""
        UPDATE iam.user_role_assignment AS assignment
        SET user_id = split.seller_id, version = assignment.version + 1
        FROM seller_identity_split AS split
        WHERE assignment.user_id = split.source_id
        AND assignment.vendor_id IS NOT NULL AND assignment.revoked_at IS NULL
    """)
    op.execute("""
        UPDATE iam.user_session AS session
        SET revoked_at = now(), revoke_reason = 'SELLER_ACCOUNT_SPLIT'
        FROM seller_identity_split AS split
        WHERE session.user_id = split.source_id AND session.revoked_at IS NULL
    """)
    op.execute("""
        UPDATE iam.user_account AS account
        SET auth_version = account.auth_version + 1, updated_at = now()
        FROM seller_identity_split AS split WHERE account.user_id = split.source_id
    """)


def upgrade() -> None:
    """Split established sellers and staff while keeping customer identities intact."""
    op.execute("SET LOCAL row_security = off")
    op.add_column(
        "user_account",
        sa.Column("portal", sa.String(16), nullable=False, server_default="customer"),
        schema="iam",
    )
    op.create_check_constraint(
        "ck_user_account_portal", "user_account", "portal IN ('customer', 'vendor')", schema="iam",
    )
    _replace_identifier_indexes(scoped=True)
    op.execute("""
        UPDATE iam.user_account AS account SET portal = 'vendor'
        FROM iam.otp_challenge AS challenge
        WHERE account.status = 'PENDING' AND account.registration_otp_id = challenge.otp_id
        AND challenge.user_id = account.user_id AND challenge.purpose = 'VENDOR_REGISTER'
    """)
    _create_seller_identities()
    _transfer_seller_access()


def downgrade() -> None:
    """Restore global uniqueness only when doing so would lose no independent account."""
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM iam.user_account WHERE email IS NOT NULL
                GROUP BY email HAVING count(*) > 1
            ) OR EXISTS (
                SELECT 1 FROM iam.user_account WHERE phone_e164 IS NOT NULL
                GROUP BY phone_e164 HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade independent seller/customer accounts with overlapping identifiers.';
            END IF;
        END $$;
    """)
    _replace_identifier_indexes(scoped=False)
    op.drop_constraint("ck_user_account_portal", "user_account", schema="iam", type_="check")
    op.drop_column("user_account", "portal", schema="iam")
