"""Persist seller review feedback for correction and resubmission."""

from alembic import op

revision = "20261211_0051"
down_revision = "20261211_0050"
branch_labels = None
depends_on = None

_CATALOG_READ = (
    "catalog.category, catalog.category_translation, catalog.category_country, "
    "catalog.category_change_request, catalog.brand, catalog.brand_country, catalog.brand_request, "
    "catalog.product, catalog.product_translation, catalog.product_country, "
    "catalog.sku, catalog.seller_offer, catalog.offer_country"
)
_CATALOG_INSERT = (
    "catalog.category, catalog.category_country, catalog.brand, catalog.brand_country"
)
_SCOPED_UPDATES = (
    "(verification_status, verified_by, verified_at) ON vendor.vendor_payout_account",
    "(parent_id, updated_at) ON catalog.category",
    "(enabled) ON catalog.category_country",
    "(enabled) ON catalog.brand_country",
    "(category_id, status, reviewed_by) ON catalog.category_change_request",
    "(brand_id, status, reviewed_by) ON catalog.brand_request",
    "(status, updated_at) ON catalog.product",
    "(moderation_status) ON catalog.product_country",
    "(status, updated_at) ON catalog.seller_offer",
    "(publication_status) ON catalog.offer_country",
)


def upgrade() -> None:
    """Make feedback available and enable scoped seller operations at runtime."""
    op.execute("ALTER TABLE vendor.vendor_country ADD COLUMN review_reason varchar(500)")
    op.execute("""
        GRANT SELECT ON vendor.vendor, vendor.vendor_country, vendor.vendor_document,
            vendor.store, vendor.store_translation, vendor.warehouse TO sukilo_runtime;
        GRANT SELECT (vendor_country_id, vendor_payout_account_id, account_type, currency_code,
            account_number_masked, is_default, verification_status, created_at)
            ON vendor.vendor_payout_account TO sukilo_runtime;
        GRANT INSERT ON vendor.vendor, vendor.vendor_country, vendor.vendor_document, vendor.vendor_member
            TO sukilo_runtime;
        GRANT SELECT (created_at, vendor_id, user_id, status) ON vendor.vendor_member TO sukilo_runtime;
        GRANT UPDATE (legal_name, display_name, vendor_type, status, version, updated_at)
            ON vendor.vendor TO sukilo_runtime;
        GRANT UPDATE (onboarding_status, review_reason, approved_at, approved_by,
            selling_enabled, payout_enabled, version, updated_at, onboarding_policy_version,
            terms_version, terms_accepted_at, business_registration_no, tax_registration_no,
            vat_registration_no, business_address, licensing_jurisdiction, licensing_authority, vat_registered)
            ON vendor.vendor_country TO sukilo_runtime
    """)
    op.execute(f"GRANT SELECT ON {_CATALOG_READ} TO sukilo_runtime")
    op.execute(f"GRANT INSERT ON {_CATALOG_INSERT} TO sukilo_runtime")
    for update in _SCOPED_UPDATES:
        op.execute(f"GRANT UPDATE {update} TO sukilo_runtime")


def downgrade() -> None:
    """Remove seller feedback and revert the runtime grants from this revision."""
    op.execute("""
        REVOKE SELECT ON vendor.vendor, vendor.vendor_country, vendor.vendor_document,
            vendor.store, vendor.store_translation, vendor.warehouse FROM sukilo_runtime;
        REVOKE SELECT (vendor_country_id, vendor_payout_account_id, account_type, currency_code,
            account_number_masked, is_default, verification_status, created_at)
            ON vendor.vendor_payout_account FROM sukilo_runtime;
        REVOKE INSERT ON vendor.vendor, vendor.vendor_country, vendor.vendor_document, vendor.vendor_member
            FROM sukilo_runtime;
        REVOKE SELECT (created_at, vendor_id, user_id, status) ON vendor.vendor_member FROM sukilo_runtime;
        REVOKE UPDATE (legal_name, display_name, vendor_type, status, version, updated_at)
            ON vendor.vendor FROM sukilo_runtime;
        REVOKE UPDATE (onboarding_status, review_reason, approved_at, approved_by,
            selling_enabled, payout_enabled, version, updated_at, onboarding_policy_version,
            terms_version, terms_accepted_at, business_registration_no, tax_registration_no,
            vat_registration_no, business_address, licensing_jurisdiction, licensing_authority, vat_registered)
            ON vendor.vendor_country FROM sukilo_runtime
    """)
    for update in _SCOPED_UPDATES:
        op.execute(f"REVOKE UPDATE {update} FROM sukilo_runtime")
    op.execute(f"REVOKE INSERT ON {_CATALOG_INSERT} FROM sukilo_runtime")
    op.execute(f"REVOKE SELECT ON {_CATALOG_READ} FROM sukilo_runtime")
    op.drop_column("vendor_country", "review_reason", schema="vendor")
