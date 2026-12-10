"""Provision the first global Super Admin from an offline operator console."""

import argparse
import sys
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from getpass import GetPassWarning, getpass
from typing import Annotated
from uuid import UUID, uuid4

from pydantic import BaseModel, EmailStr, StringConstraints, ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.commands.bootstrap_super_admin import SuperAdminBootstrapError, bootstrap_super_admin
from app.core.config import settings
from app.core.identifiers import IdentifierValidationError, normalize_email, normalize_phone_e164
from app.core.transactions import DatabaseTransaction
from app.modules.identity.models import UserAccount
from app.modules.identity.passwords import PasswordHasher
from app.modules.identity.repository import AccountRepository
from app.modules.identity.schemas import NewPassword, RegistrationName
from app.modules.identity.types import AccountStatus, AuthPortal
from app.ports.audit import AuditEventInput


class NewSuperAdmin(BaseModel):
    """Supply contact details and attest to offline email verification."""

    verified_email: EmailStr
    first_name: RegistrationName
    last_name: RegistrationName
    phone: str | None = None
    password: NewPassword
    approval_reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


@dataclass(frozen=True, slots=True)
class _BootstrapAuditWriter:
    approval_reference: str

    def stage(self, event: AuditEventInput, transaction: DatabaseTransaction) -> None:
        """Store the approval reference in the same transaction as the grant."""
        transaction.session.execute(text("""
            INSERT INTO iam.super_admin_bootstrap_event (assignment_id, correlation_id, action, approval_reference)
            VALUES (:assignment_id, :correlation_id, :action, :approval_reference)
        """), {
            "assignment_id": event.resource_id, "correlation_id": event.correlation_id,
            "action": event.action, "approval_reference": self.approval_reference,
        })


def create_super_admin(db: Session, request: NewSuperAdmin) -> tuple[UUID, UUID]:
    """Create the account, global assignment, and audit record atomically."""
    email = normalize_email(request.verified_email)
    phone = normalize_phone_e164(request.phone) if request.phone is not None else None
    accounts = AccountRepository(db)
    account_id = uuid4()
    try:
        db.execute(text("SET LOCAL row_security = off"))
        if accounts.get_by_email(email, portal=AuthPortal.CUSTOMER) is not None:
            raise SuperAdminBootstrapError("That email already has an account. No account was changed.")
        if phone is not None and accounts.get_by_phone(phone, portal=AuthPortal.CUSTOMER) is not None:
            raise SuperAdminBootstrapError("That phone number is already in use.")
        accounts.add(UserAccount(
            user_id=account_id, email=email, first_name=request.first_name, last_name=request.last_name,
            phone_e164=phone, password_hash=PasswordHasher().hash_password(request.password),
            portal=AuthPortal.CUSTOMER, status=AccountStatus.ACTIVE, email_verified_at=datetime.now(UTC),
        ))
        accounts.flush()
        assignment_id = bootstrap_super_admin(
            db=db, target_user_id=account_id, offline_approval_reference=request.approval_reference,
            allow_recovery=False, correlation_id=uuid4(), audit_writer=_BootstrapAuditWriter(request.approval_reference),
        )
    except (SuperAdminBootstrapError, SQLAlchemyError):
        db.rollback()
        raise
    return account_id, assignment_id


def _read_password() -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass("Password: ")
        if getpass("Confirm password: ") != password:
            raise SuperAdminBootstrapError("Passwords do not match.")
    return password


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Create the first global Sukilo Super Admin.")
    parser.add_argument("--verified-email", required=True, help="Email ownership verified by the operator offline.")
    parser.add_argument("--first-name", required=True)
    parser.add_argument("--last-name", required=True)
    parser.add_argument("--phone", help="Optional contact number in international E.164 format.")
    parser.add_argument("--approval-reference", required=True, help="Offline approval record or ticket reference.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Read operator inputs and provision the administrator without printing secrets."""
    args = _parser().parse_args(argv)
    url = settings.SUPER_ADMIN_BOOTSTRAP_DATABASE_URL
    if not url and settings.APP_ENV.casefold() == "production":
        print("Set SUPER_ADMIN_BOOTSTRAP_DATABASE_URL to the privileged offline connection.", file=sys.stderr)
        return 2
    try:
        request = NewSuperAdmin(**vars(args), password=_read_password())
        engine = create_engine(url or settings.DATABASE_URL, hide_parameters=True)
        try:
            with Session(engine) as db:
                account_id, assignment_id = create_super_admin(db, request)
        finally:
            engine.dispose()
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_context=False, include_url=False):
            print(f"{error['loc'][0]}: {error['msg']}", file=sys.stderr)
        return 2
    except (IdentifierValidationError, SuperAdminBootstrapError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (EOFError, GetPassWarning, KeyboardInterrupt):
        print("Provisioning cancelled; an interactive password prompt is required.", file=sys.stderr)
        return 2
    except SQLAlchemyError:
        print("Provisioning failed. Check the privileged database connection and run the migrations.", file=sys.stderr)
        return 1
    print(f"Created SUPER_ADMIN (GLOBAL). Account: {account_id}. Assignment: {assignment_id}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
