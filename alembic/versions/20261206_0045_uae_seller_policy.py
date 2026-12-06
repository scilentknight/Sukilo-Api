"""Publish the UAE licensing checklist without rewriting prior applications."""

import json

import sqlalchemy as sa
from alembic import op

revision = "20261206_0045"
down_revision = "20261206_0044"
branch_labels = None
depends_on = None

_UAE_POLICY = {
    "source": "SUKILO_UAE_LICENSING_CHECKLIST",
    "fields": {
        "business_registration_no": "UAE trade or e-commerce licence number",
        "business_address": "Registered business address",
        "licensing_jurisdiction": "MAINLAND or FREE_ZONE",
        "licensing_authority": "Emirate or free-zone authority shown on the licence",
        "vat_registered": "Whether the seller is registered for UAE VAT",
    },
    "documents": {
        "REGISTRATION": "Valid UAE licence covering the proposed online selling activity",
        "OWNER_ID": "Valid Emirates ID or passport for the owner or authorized signatory",
    },
    "owner_id_kinds": ["EMIRATES_ID", "PASSPORT"],
    "document_expiry_required": ["REGISTRATION", "OWNER_ID"],
    "recheck_on_approval": True,
    "vat_registration": {
        "number_digits": 15,
        "document_type": "TAX",
        "document_label": "Federal Tax Authority VAT registration certificate",
    },
    "notes": [
        "Check the licensing authority, permitted activity, and any required approvals.",
        "For a free-zone seller, confirm the applicable mainland sales approvals or arrangements.",
        "If the applicant is a representative, confirm their authority to act for the seller.",
        "A non-VAT-registered declaration is not a determination of VAT liability.",
    ],
}


def _owner_id_constraint(kinds: str) -> None:
    op.create_check_constraint(
        "ck_vendor_document_owner_id_kind",
        "vendor_document",
        f"owner_id_kind IS NULL OR (document_type = 'OWNER_ID' AND owner_id_kind IN ({kinds}))",
        schema="vendor",
    )


def upgrade() -> None:
    """Add licence and VAT fields and publish the next UAE policy version."""
    for column in (
        sa.Column("licensing_jurisdiction", sa.String(16)),
        sa.Column("licensing_authority", sa.String(160)),
        sa.Column("vat_registered", sa.Boolean()),
    ):
        op.add_column("vendor_country", column, schema="vendor")
    op.create_check_constraint(
        "ck_vendor_country_licensing_jurisdiction",
        "vendor_country", "licensing_jurisdiction IN ('MAINLAND','FREE_ZONE')", schema="vendor",
    )
    op.drop_constraint("ck_vendor_document_owner_id_kind", "vendor_document", schema="vendor")
    _owner_id_constraint("'CITIZENSHIP_ID','PASSPORT','EMIRATES_ID'")
    company = {
        **_UAE_POLICY,
        "documents": {**_UAE_POLICY["documents"], "BANK": "Bank proof in the company's legal name"},
    }
    payload = {"entity_types": {
        "COMPANY": company, "SOLE_TRADER": _UAE_POLICY, "INDIVIDUAL": _UAE_POLICY,
    }}
    statement = sa.text("""
        INSERT INTO market.country_policy
            (country_id, policy_type, version, payload, effective_from, status, created_by)
        SELECT country_id, policy_type, 2, CAST(:payload AS jsonb), now(), 'ACTIVE', created_by
        FROM market.country_policy
        JOIN market.country USING (country_id)
        WHERE code = 'AE' AND policy_type = 'SELLER_ONBOARDING' AND version = 1
    """).bindparams(sa.bindparam("payload", json.dumps(payload), type_=sa.Text()))
    op.execute(statement)


def downgrade() -> None:
    """Restore the previous UAE checklist and keep uploaded document files."""
    op.execute("""
        DELETE FROM market.country_policy USING market.country
        WHERE market.country_policy.country_id = market.country.country_id
          AND market.country.code = 'AE' AND policy_type = 'SELLER_ONBOARDING' AND version = 2
    """)
    op.drop_constraint("ck_vendor_document_owner_id_kind", "vendor_document", schema="vendor")
    op.execute("UPDATE vendor.vendor_document SET owner_id_kind = NULL WHERE owner_id_kind = 'EMIRATES_ID'")
    _owner_id_constraint("'CITIZENSHIP_ID','PASSPORT'")
    op.drop_constraint(
        "ck_vendor_country_licensing_jurisdiction", "vendor_country", schema="vendor",
    )
    for column in ("vat_registered", "licensing_authority", "licensing_jurisdiction"):
        op.drop_column("vendor_country", column, schema="vendor")
