"""Seed product moderation and offer publication permissions.

Revision ID: 20261028_0041
Revises: 20261028_0040
Create Date: 2026-10-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.modules.access.catalog import PERMISSIONS, ROLES

revision: str = "20261028_0041"
down_revision: str | Sequence[str] | None = "20261028_0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_PERMISSION_CODES = (
    "catalog.product.moderate",
    "catalog.offer.publish",
)
GRANTED_PERMISSION_CODES = (
    "catalog.product.write",
    "catalog.product.moderate",
    "catalog.offer.publish",
)


def upgrade() -> None:
    """Grant offer publication to vendor owners and moderation to country operations."""
    permission_table = sa.table(
        "permission",
        sa.column("permission_id", postgresql.UUID(as_uuid=True)),
        sa.column("code", sa.String()),
        sa.column("description", sa.Text()),
        sa.column("status", sa.String()),
        schema="iam",
    )
    mapping_table = sa.table(
        "role_permission",
        sa.column("role_id", postgresql.UUID(as_uuid=True)),
        sa.column("permission_id", postgresql.UUID(as_uuid=True)),
        schema="iam",
    )
    permissions = [
        permission for permission in PERMISSIONS if permission.code in NEW_PERMISSION_CODES
    ]
    _insert_idempotently(
        permission_table,
        [
            {
                "permission_id": permission.permission_id,
                "code": permission.code,
                "description": permission.description,
                "status": "ACTIVE",
            }
            for permission in permissions
        ],
        ["permission_id"],
    )
    role_ids = {role.code: role.role_id for role in ROLES}
    permission_ids = {permission.code: permission.permission_id for permission in PERMISSIONS}
    mappings = [
        {
            "role_id": role_ids[role_code],
            "permission_id": permission_ids[permission_code],
        }
        for role_code, permission_codes in {
            "SUPER_ADMIN": GRANTED_PERMISSION_CODES,
            "VENDOR_OWNER": ("catalog.product.write", "catalog.offer.publish"),
            "COUNTRY_OPERATIONS": ("catalog.product.moderate",),
        }.items()
        for permission_code in permission_codes
        if permission_code in GRANTED_PERMISSION_CODES
    ]
    _insert_idempotently(mapping_table, mappings, ["role_id", "permission_id"])


def downgrade() -> None:
    """Remove offer permissions and the vendor-owner product write grant."""
    permission_ids = ", ".join(
        f"'{permission.permission_id}'"
        for permission in PERMISSIONS
        if permission.code in NEW_PERMISSION_CODES
    )
    owner = next(role for role in ROLES if role.code == "VENDOR_OWNER")
    product_write = next(
        permission for permission in PERMISSIONS if permission.code == "catalog.product.write"
    )
    op.execute(
        sa.text(
            "DELETE FROM iam.role_permission "
            f"WHERE role_id = '{owner.role_id}' "
            f"AND permission_id = '{product_write.permission_id}'"
        )
    )
    op.execute(
        sa.text(f"DELETE FROM iam.role_permission WHERE permission_id IN ({permission_ids})")
    )
    op.execute(sa.text(f"DELETE FROM iam.permission WHERE permission_id IN ({permission_ids})"))


def _insert_idempotently(
    table: sa.TableClause,
    rows: list[dict[str, object]],
    index_elements: list[str],
) -> None:
    """Insert catalog rows without failing when they already exist."""
    if not rows:
        return
    statement = postgresql.insert(table).values(rows)
    op.get_bind().execute(statement.on_conflict_do_nothing(index_elements=index_elements))
