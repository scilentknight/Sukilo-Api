"""Verify offline Super Admin provisioning against a migrated database."""

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.commands.bootstrap_super_admin import SuperAdminBootstrapError
from app.commands.create_super_admin import NewSuperAdmin, create_super_admin
from app.modules.identity.passwords import PasswordHasher
from tests.integration.vendor.test_vendor_repository import _alembic, _create_temporary_database, _drop_database
from tests.password_fixtures import make_test_password


def test_create_super_admin_is_global_audited_and_atomic() -> None:
    """Create the first administrator and roll back a second account on rejection."""
    url = _create_temporary_database()
    if url is None:
        pytest.skip("PostgreSQL is unavailable.")
    engine = create_engine(url)
    password = make_test_password()
    try:
        _alembic(url, "upgrade", "head")
        with Session(engine) as db:
            request = NewSuperAdmin(
                verified_email="bootstrap@example.com", first_name="Test", last_name="Admin",
                password=password, approval_reference="OPS-123",
            )
            account_id, assignment_id = create_super_admin(db, request)
            row = db.execute(text("""
                SELECT account.portal, account.password_hash, account.email_verified_at,
                    role.code, assignment.scope_type, assignment.country_id, assignment.vendor_id,
                    event.approval_reference
                FROM iam.user_account AS account
                JOIN iam.user_role_assignment AS assignment USING (user_id)
                JOIN iam.role AS role USING (role_id)
                JOIN iam.super_admin_bootstrap_event AS event USING (assignment_id)
                WHERE account.user_id = :user_id AND assignment.assignment_id = :assignment_id
            """), {"user_id": account_id, "assignment_id": assignment_id}).one()
            assert row.portal == "customer"
            assert PasswordHasher().verify_password(password, row.password_hash).valid
            assert row.email_verified_at is not None
            assert row[3:] == ("SUPER_ADMIN", "GLOBAL", None, None, "OPS-123")
            with pytest.raises(SuperAdminBootstrapError, match="already exists"):
                create_super_admin(db, request.model_copy(update={"verified_email": "second@example.com"}))
            assert db.scalar(text("SELECT count(*) FROM iam.user_account WHERE email = 'second@example.com'")) == 0
    finally:
        engine.dispose()
        _drop_database(url)
