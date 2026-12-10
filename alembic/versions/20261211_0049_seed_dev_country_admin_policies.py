"""Seed the four default Country Admin checklists for development databases."""

import json
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "20261211_0049"
down_revision = "20261211_0048"
branch_labels = None
depends_on = None

# Closed system author created by 20261206_0044, before any human admin exists.
_SYSTEM_USER = "c50ac85f-6c2b-45d7-98e9-474a12aa0044"
_POLICY_TYPE = "COUNTRY_ADMIN_ONBOARDING"
_IDENTITY_OPTIONS = {
    "NP": (
        "Provide one Nepali identity document",
        (
            ("NP_CITIZENSHIP_CERTIFICATE", "Nepali Citizenship Certificate"),
            ("NP_NATIONAL_ID", "Nepal National Identity Card (NID)"),
            ("NP_PASSPORT", "Valid Nepali passport"),
        ),
    ),
    "VN": (
        "Provide one Vietnamese identity document",
        (
            ("VN_IDENTITY_CARD", "Valid Vietnamese identity card (Thẻ căn cước or unexpired CCCD)"),
            ("VN_PASSPORT", "Valid Vietnamese passport"),
        ),
    ),
    "KH": (
        "Provide one Cambodian identity document",
        (
            ("KH_NATIONAL_ID", "Valid Khmer National Identity Card"),
            ("KH_PASSPORT", "Valid Cambodian passport"),
        ),
    ),
}
_COUNTRIES = ("NP", "AE", "VN", "KH")


def _policy_id(country_code: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"sukilo:20261211_0049:country-admin:{country_code}")


def _checklist(country_code: str) -> dict[str, object]:
    if country_code == "AE":
        return {"documents": [{"code": "AE_EMIRATES_ID", "label": "Valid Emirates ID"}]}
    label, options = _IDENTITY_OPTIONS[country_code]
    return {"one_of": [{
        "code": "IDENTITY", "label": label,
        "options": [{"code": code, "label": name} for code, name in options],
    }]}


def upgrade() -> None:
    """Activate starter policies in development without replacing existing policies."""
    if settings.APP_ENV.casefold() != "development":
        return
    for country_code in _COUNTRIES:
        op.execute(sa.text("""
            INSERT INTO market.country_policy
                (country_policy_id, country_id, policy_type, version, payload, effective_from, status, created_by)
            SELECT CAST(:policy_id AS uuid), c.country_id, :kind, 1, CAST(:payload AS jsonb),
                now(), 'ACTIVE', CAST(:actor AS uuid)
            FROM market.country c
            WHERE c.code = :country_code AND NOT EXISTS (
                SELECT 1 FROM market.country_policy p
                WHERE p.country_id = c.country_id AND p.policy_type = :kind
            )
            ON CONFLICT (country_id, policy_type, version) DO NOTHING
        """).bindparams(
            sa.bindparam("policy_id", str(_policy_id(country_code)), type_=sa.Text()),
            sa.bindparam("kind", _POLICY_TYPE, type_=sa.String(64)),
            sa.bindparam("payload", json.dumps(_checklist(country_code)), type_=sa.Text()),
            sa.bindparam("actor", _SYSTEM_USER, type_=sa.Text()),
            sa.bindparam("country_code", country_code, type_=sa.String(2)),
        ))


def downgrade() -> None:
    """Remove only starter policies created by this revision."""
    for country_code in _COUNTRIES:
        op.execute(sa.text("""
            DELETE FROM market.country_policy
            WHERE country_policy_id = CAST(:policy_id AS uuid)
              AND policy_type = :kind AND created_by = CAST(:actor AS uuid)
        """).bindparams(
            sa.bindparam("policy_id", str(_policy_id(country_code)), type_=sa.Text()),
            sa.bindparam("kind", _POLICY_TYPE, type_=sa.String(64)),
            sa.bindparam("actor", _SYSTEM_USER, type_=sa.Text()),
        ))
