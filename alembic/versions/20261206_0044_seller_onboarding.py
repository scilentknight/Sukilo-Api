"""Persist seller onboarding policies, private details, and document files."""

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261206_0044"
down_revision = "20261206_0043"
branch_labels = None
depends_on = None

_SYSTEM_USER = "c50ac85f-6c2b-45d7-98e9-474a12aa0044"
_POLICY_TYPES = ("SELLER_ONBOARDING", "SELLER_TERMS", "TERMS", "PRIVACY",
                 "MARKETING_EMAIL", "MARKETING_SMS", "ANALYTICS")
_TAX_LABELS = {
    "NP": "Permanent Account Number (PAN)",
    "VN": "Tax code (MST)",
    "KH": "Tax Identification Number (TIN)",
}
_BASELINE = {
    "COMPANY": {"documents": {"REGISTRATION": "Business registration certificate"}},
    "SOLE_TRADER": {"documents": {"REGISTRATION": "Business registration certificate"}},
    "INDIVIDUAL": {"documents": {"OWNER_ID": "Owner identification"}},
}


def _seller_policy(code: str) -> dict[str, object]:
    tax = _TAX_LABELS.get(code)
    if tax is None:
        return {"entity_types": _BASELINE}
    company = {
        "source": "SUKILO_COMPANY_CHECKLIST",
        "fields": {
            "business_registration_no": "Company registration number",
            "tax_registration_no": tax,
            "vat_registration_no": "VAT registration number",
            "business_address": "Registered business address",
        },
        "documents": {
            "REGISTRATION": "Company registration certificate",
            "TAX": f"{tax} registration evidence",
            "OWNER_ID": "Owner or director citizenship ID or passport",
            "BANK": "Company bank proof showing the account holder and account details",
        },
        "owner_id_kinds": ["CITIZENSHIP_ID", "PASSPORT"],
    }
    return {"entity_types": {**_BASELINE, "COMPANY": company}}


def _seed_policies() -> None:
    op.execute(f"""
        INSERT INTO iam.user_account (user_id, status, closed_at)
        VALUES ('{_SYSTEM_USER}', 'CLOSED', now())
    """)
    for code in ("NP", "AE", "VN", "KH"):
        for policy_type in _POLICY_TYPES:
            payload = (
                _seller_policy(code) if policy_type == "SELLER_ONBOARDING"
                else {"external_version": "dev-1"}
            )
            sql = sa.text(f"""
                INSERT INTO market.country_policy
                    (country_id, policy_type, version, payload, effective_from, status, created_by)
                SELECT country_id, '{policy_type}', 1, CAST(:payload AS jsonb),
                    now(), 'ACTIVE', '{_SYSTEM_USER}'
                FROM market.country WHERE code = '{code}'
            """).bindparams(sa.bindparam("payload", json.dumps(payload), type_=sa.Text()))
            op.execute(sql)


def upgrade() -> None:
    """Keep seller evidence private and seed the first supported checklists."""
    for column in (
        sa.Column("vat_registration_no", sa.String(120)),
        sa.Column("business_address", sa.String(500)),
        sa.Column("onboarding_policy_version", sa.Integer()),
    ):
        op.add_column("vendor_country", column, schema="vendor")
    op.add_column("vendor_document", sa.Column("owner_id_kind", sa.String(24)), schema="vendor")
    op.create_check_constraint(
        "ck_vendor_document_owner_id_kind",
        "vendor_document",
        "owner_id_kind IS NULL OR "
        "(document_type = 'OWNER_ID' AND owner_id_kind IN ('CITIZENSHIP_ID','PASSPORT'))",
        schema="vendor",
    )
    op.create_table(
        "private_document_file",
        sa.Column("storage_key", sa.String(255), primary_key=True),
        sa.Column("content", postgresql.BYTEA(), nullable=False),
        sa.Column("encrypted", sa.Boolean(), nullable=False),
        schema="vendor",
    )
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sukilo_runtime') THEN
                GRANT USAGE ON SCHEMA vendor TO sukilo_runtime;
                GRANT SELECT, INSERT ON vendor.private_document_file TO sukilo_runtime;
            END IF;
        END $$;
    """)
    _seed_policies()


def downgrade() -> None:
    """Remove seller policy additions and associated private data."""
    op.execute(f"DELETE FROM market.country_policy WHERE created_by = '{_SYSTEM_USER}'")
    op.execute(f"DELETE FROM iam.user_account WHERE user_id = '{_SYSTEM_USER}'")
    op.drop_table("private_document_file", schema="vendor")
    op.drop_constraint("ck_vendor_document_owner_id_kind", "vendor_document", schema="vendor")
    op.drop_column("vendor_document", "owner_id_kind", schema="vendor")
    for column in ("onboarding_policy_version", "business_address", "vat_registration_no"):
        op.drop_column("vendor_country", column, schema="vendor")
