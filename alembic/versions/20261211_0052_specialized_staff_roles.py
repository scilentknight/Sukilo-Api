"""Seed separate marketplace and vendor staff responsibilities."""

from uuid import UUID, uuid5

import sqlalchemy as sa
from alembic import op

revision = "20261211_0052"
down_revision = "20261211_0051"
branch_labels = None
depends_on = None

_NAMESPACE = UUID("4927ba3e-f9b6-4c0a-a8cc-c8d01307392b")
_ROLES = (
    ("COUNTRY_CATALOG_MODERATOR", "Country Catalog Moderator", "COUNTRY"),
    ("COUNTRY_MARKETING", "Country Marketing", "COUNTRY"),
    ("VENDOR_CATALOG_STAFF", "Vendor Catalog Staff", "VENDOR"),
    ("VENDOR_FULFILLMENT_STAFF", "Vendor Fulfillment Staff", "VENDOR"),
    ("VENDOR_FINANCE_STAFF", "Vendor Finance Staff", "VENDOR"),
    ("VENDOR_MARKETING_STAFF", "Vendor Marketing Staff", "VENDOR"),
    ("VENDOR_SUPPORT_STAFF", "Vendor Support Staff", "VENDOR"),
)
_CATALOG = ("catalog.category.enable", "catalog.brand.review", "catalog.product.moderate")
_FINANCE = ("vendor.payout.verify",)
_MAPPINGS = {
    "COUNTRY_CATALOG_MODERATOR": _CATALOG,
    "COUNTRY_FINANCE": _FINANCE,
    "VENDOR_CATALOG_STAFF": ("catalog.product.write", "catalog.taxonomy.request"),
    "VENDOR_FULFILLMENT_STAFF": ("vendor.warehouse.write",),
}


def upgrade() -> None:
    """Separate catalog, finance, and seller review permissions."""
    op.execute("""
        ALTER TABLE iam.country_admin_application
        DROP CONSTRAINT country_admin_application_role_code_check,
        ADD CONSTRAINT country_admin_application_role_code_check CHECK (role_code IN (
            'COUNTRY_ADMIN', 'COUNTRY_OPERATIONS', 'COUNTRY_FINANCE',
            'COUNTRY_CATALOG_MODERATOR', 'COUNTRY_MARKETING', 'MODERATOR_SUPPORT'
        ))
    """)
    op.execute("""
        CREATE TABLE vendor.private_staff_proof (
            storage_key varchar(255) PRIMARY KEY,
            content bytea NOT NULL,
            encrypted boolean NOT NULL CHECK (encrypted)
        );
        GRANT SELECT, INSERT, DELETE ON vendor.private_staff_proof TO sukilo_runtime;
        GRANT SELECT, INSERT, UPDATE ON vendor.vendor_invitation TO sukilo_runtime;
        GRANT SELECT, UPDATE ON vendor.vendor_member TO sukilo_runtime;
        ALTER TABLE vendor.vendor_invitation
        ADD COLUMN staff_role_code varchar(32) REFERENCES iam.role(code),
        ADD COLUMN review_status varchar(24) CHECK (review_status IN (
            'INVITED', 'DRAFT', 'SUBMITTED', 'CORRECTIONS_REQUIRED', 'REJECTED', 'APPROVED'
        )),
        ADD COLUMN review_reason varchar(500),
        ADD COLUMN submission_revision integer NOT NULL DEFAULT 0 CHECK (submission_revision >= 0),
        ADD COLUMN evidence_storage_key varchar(255) REFERENCES vendor.private_staff_proof(storage_key)
    """)
    op.execute("""
        UPDATE vendor.vendor_invitation AS invitation
        SET staff_role_code = 'VENDOR_STAFF', review_status = 'APPROVED'
        WHERE invitation.accepted_at IS NOT NULL AND invitation.revoked_at IS NULL
          AND EXISTS (
              SELECT 1 FROM iam.user_role_assignment AS assignment JOIN iam.role AS role USING (role_id)
              WHERE role.code = 'VENDOR_STAFF' AND assignment.revoked_at IS NULL
                AND assignment.scope_type = 'VENDOR'
                AND assignment.user_id = invitation.user_id AND assignment.vendor_id = invitation.vendor_id
                AND assignment.country_id = invitation.country_id
                AND (assignment.valid_from IS NULL OR assignment.valid_from <= now())
                AND (assignment.valid_to IS NULL OR assignment.valid_to > now())
          )
    """)
    for code, name, scope in _ROLES:
        op.get_bind().execute(sa.text("""
            INSERT INTO iam.role (role_id, code, name, scope_type, status, is_system)
            VALUES (:id, :code, :name, :scope, 'ACTIVE', true)
        """), {"id": uuid5(_NAMESPACE, f"role:{code}"), "code": code, "name": name, "scope": scope})
    for role, permissions in _MAPPINGS.items():
        for permission in permissions:
            _grant(role, permission)
    for permission in (*_CATALOG, *_FINANCE):
        _remove("COUNTRY_OPERATIONS", permission)


def downgrade() -> None:
    """Restore the old mapping; foreign keys protect assigned roles."""
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM vendor.vendor_invitation WHERE staff_role_code IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade with reviewed vendor staff invitations';
            END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE vendor.vendor_invitation DROP COLUMN evidence_storage_key,
        DROP COLUMN submission_revision, DROP COLUMN review_reason, DROP COLUMN review_status, DROP COLUMN staff_role_code
    """)
    op.execute("DROP TABLE vendor.private_staff_proof")
    op.execute("REVOKE SELECT, INSERT, UPDATE ON vendor.vendor_invitation FROM sukilo_runtime")
    op.execute("REVOKE SELECT, UPDATE ON vendor.vendor_member FROM sukilo_runtime")
    op.execute("""
        ALTER TABLE iam.country_admin_application
        DROP CONSTRAINT country_admin_application_role_code_check,
        ADD CONSTRAINT country_admin_application_role_code_check
        CHECK (role_code IN ('COUNTRY_ADMIN', 'COUNTRY_OPERATIONS'))
    """)
    for permission in (*_CATALOG, *_FINANCE):
        _grant("COUNTRY_OPERATIONS", permission)
    for role, permissions in _MAPPINGS.items():
        for permission in permissions:
            _remove(role, permission)
    for code, _, _ in _ROLES:
        op.get_bind().execute(sa.text("DELETE FROM iam.role WHERE code = :code"), {"code": code})


def _grant(role: str, permission: str) -> None:
    op.get_bind().execute(sa.text("""
        INSERT INTO iam.role_permission (role_id, permission_id)
        SELECT role.role_id, permission.permission_id FROM iam.role CROSS JOIN iam.permission
        WHERE role.code = :role AND permission.code = :permission
        ON CONFLICT DO NOTHING
    """), {"role": role, "permission": permission})


def _remove(role: str, permission: str) -> None:
    op.get_bind().execute(sa.text("""
        DELETE FROM iam.role_permission AS mapping USING iam.role, iam.permission
        WHERE mapping.role_id = role.role_id AND mapping.permission_id = permission.permission_id
          AND role.code = :role AND permission.code = :permission
    """), {"role": role, "permission": permission})
