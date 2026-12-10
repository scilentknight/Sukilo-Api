"""Grant and check vendor badges without using the public assignment route."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth_context import AuthContext
from app.core.database_context import AuthorizationMode, DatabaseRequestContext, bind_database_context
from app.modules.access.models import Role, UserRoleAssignment
from app.modules.access.policies import (
    AuthorizationRequest,
    PolicyEvaluator,
    ResourceScope,
)
from app.modules.access.repository import AssignmentRepository
from app.modules.access.types import ScopeType
from app.modules.identity.models import UserAccount
from app.modules.vendor.types import VendorStaffRole

_COUNTRY_ADMIN_REVIEW_PERMISSIONS = frozenset({
    "vendor.application.review", "vendor.application.approve", "vendor.payout.verify",
    "catalog.category.enable", "catalog.brand.review", "catalog.product.moderate", "catalog.offer.publish",
})


class VendorGrantError(Exception):
    """Report a vendor badge that cannot be stored."""


class VendorAuthorizer(Protocol):
    """Decide whether an actor may review or manage one seller scope."""

    def allows(
        self,
        actor: AuthContext,
        permission: str,
        country_id: UUID,
        vendor_id: UUID | None,
    ) -> bool:
        """Return whether the actor holds the permission in scope."""
        ...


class VendorRoleGranter(Protocol):
    """Change vendor badges inside the caller's transaction."""

    def grant_vendor_owner(
        self,
        user_id: UUID,
        vendor_id: UUID,
        country_id: UUID,
        actor_user_id: UUID,
    ) -> UUID:
        """Grant VENDOR_OWNER and return the assignment id."""
        ...

    def grant_vendor_staff(
        self,
        user_id: UUID,
        vendor_id: UUID,
        country_id: UUID,
        actor_user_id: UUID,
    ) -> UUID:
        """Grant VENDOR_STAFF and return the assignment id."""
        ...

    def find_active_assignment(
        self,
        user_id: UUID,
        vendor_id: UUID,
        country_id: UUID,
        role_code: str,
    ) -> UUID | None:
        """Return an active assignment id for one vendor role."""
        ...

    def apply_vendor_staff_role(
        self, user_id: UUID, vendor_id: UUID, country_id: UUID, actor_user_id: UUID,
        role: VendorStaffRole, reason: str,
    ) -> UUID:
        """Replace only staff role assignments within one seller market."""
        ...

    def bind_staff_management(self, actor_user_id: UUID, country_id: UUID) -> None:
        """Bind assignment access after exact vendor and country authorization."""
        ...

    def revoke_assignment(
        self,
        assignment_id: UUID,
        actor_user_id: UUID,
        reason: str,
    ) -> None:
        """Revoke one vendor assignment."""
        ...


class AssignmentVendorAuthorizer:
    """Authorize vendor actions from active assignment projections."""

    def __init__(self, db: Session, clock: Callable[[], datetime]) -> None:
        """Initialize the authorizer.

        Args:
            db: Active SQLAlchemy session.
            clock: UTC time source.
        """
        self.repository = AssignmentRepository(db)
        self.evaluator = PolicyEvaluator(clock)
        self.clock = clock

    def allows(
        self,
        actor: AuthContext,
        permission: str,
        country_id: UUID,
        vendor_id: UUID | None,
    ) -> bool:
        """Return whether the actor holds the permission in scope.

        Args:
            actor: Authenticated principal.
            permission: Permission code.
            country_id: Market identifier.
            vendor_id: Organization identifier, when the scope is a vendor.

        Returns:
            Whether an active assignment covers the permission.
        """
        if vendor_id is None:
            scope = ResourceScope(ScopeType.COUNTRY, country_id, country_id, None)
        else:
            scope = ResourceScope(ScopeType.VENDOR, vendor_id, country_id, vendor_id)
        return self._allows(actor, permission, scope)

    def allows_global(self, actor: AuthContext, permission: str) -> bool:
        """Return whether the actor holds a permission at global scope.

        Args:
            actor: Authenticated principal.
            permission: Permission code.

        Returns:
            Whether an active global assignment covers the permission.
        """
        scope = ResourceScope(ScopeType.GLOBAL, None, None, None)
        return self._allows(actor, permission, scope)

    def _allows(self, actor: AuthContext, permission: str, scope: ResourceScope) -> bool:
        bind_database_context(self.repository.db, DatabaseRequestContext(
            authorization_mode=AuthorizationMode.SELF,
            actor_user_id=actor.user_id,
            effective_user_id=actor.user_id,
            action_class="ASSIGNMENT_SELF",
            correlation_id=actor.correlation_id,
        ))
        now = self.clock()
        if (
            permission in _COUNTRY_ADMIN_REVIEW_PERMISSIONS and scope.country_id is not None
            and self.repository.has_country_admin_scope(actor.user_id, scope.country_id, now)
        ):
            return True
        projections = self.repository.list_active_projections(actor.user_id, now)
        decision = self.evaluator.evaluate(
            AuthorizationRequest(actor, permission, scope, None),
            projections,
        )
        return decision.allowed


class SessionVendorRoleGranter:
    """Insert vendor role assignments on the current session."""

    def __init__(self, db: Session) -> None:
        """Initialize the granter.

        Args:
            db: Active SQLAlchemy session.
        """
        self.db = db

    def grant_vendor_owner(
        self,
        user_id: UUID,
        vendor_id: UUID,
        country_id: UUID,
        actor_user_id: UUID,
    ) -> UUID:
        """Grant VENDOR_OWNER and return the assignment id."""
        bind_database_context(self.db, DatabaseRequestContext(
            authorization_mode=AuthorizationMode.COUNTRY_OPERATOR,
            actor_user_id=actor_user_id,
            effective_user_id=actor_user_id,
            effective_country_id=country_id,
            action_class="IAM_ASSIGNMENT_GRANT",
        ))
        return self._grant("VENDOR_OWNER", user_id, vendor_id, country_id, actor_user_id)

    def grant_vendor_staff(
        self,
        user_id: UUID,
        vendor_id: UUID,
        country_id: UUID,
        actor_user_id: UUID,
    ) -> UUID:
        """Grant VENDOR_STAFF and return the assignment id."""
        return self._grant("VENDOR_STAFF", user_id, vendor_id, country_id, actor_user_id)

    def apply_vendor_staff_role(
        self, user_id: UUID, vendor_id: UUID, country_id: UUID, actor_user_id: UUID,
        role: VendorStaffRole, reason: str,
    ) -> UUID:
        """Keep exactly one staff role for this account, vendor, and market."""
        self.bind_staff_management(actor_user_id, country_id)
        current = None
        for staff_role in VendorStaffRole:
            assignment = self.find_active_assignment(user_id, vendor_id, country_id, staff_role)
            if assignment is not None:
                if staff_role == role:
                    current = assignment
                else:
                    self.revoke_assignment(assignment, actor_user_id, reason)
        if current is not None:
            return current
        return self._grant(role, user_id, vendor_id, country_id, actor_user_id)

    def bind_staff_management(self, actor_user_id: UUID, country_id: UUID) -> None:
        """Bind IAM writes after authorization in the exact vendor and market."""
        bind_database_context(self.db, DatabaseRequestContext(
            authorization_mode=AuthorizationMode.COUNTRY_OPERATOR,
            actor_user_id=actor_user_id, effective_user_id=actor_user_id,
            effective_country_id=country_id, action_class="IAM_ASSIGNMENT_GRANT",
        ))

    def revoke_assignment(
        self,
        assignment_id: UUID,
        actor_user_id: UUID,
        reason: str,
    ) -> None:
        """Revoke one vendor assignment and force a new login.

        Args:
            assignment_id: Assignment to revoke.
            actor_user_id: Account performing the revocation.
            reason: Non-empty revocation reason.
        """
        assignment = self.db.scalar(
            select(UserRoleAssignment)
            .where(UserRoleAssignment.assignment_id == assignment_id)
            .with_for_update()
        )
        if assignment is None or assignment.revoked_at is not None:
            raise VendorGrantError("Assignment is unavailable.")
        account = self._lock_account(assignment.user_id)
        account.auth_version += 1
        assignment.revoked_at = datetime.now(UTC)
        assignment.revoked_by = actor_user_id
        assignment.revocation_reason = reason
        assignment.version += 1
        self.db.flush()

    def find_active_assignment(
        self,
        user_id: UUID,
        vendor_id: UUID,
        country_id: UUID,
        role_code: str,
    ) -> UUID | None:
        """Return an active assignment id for one vendor role.

        Args:
            user_id: Account identifier.
            vendor_id: Organization identifier.
            country_id: Market identifier.
            role_code: Role code to match.

        Returns:
            Assignment id, or `None`.
        """
        role = self._role(role_code)
        statement = select(UserRoleAssignment.assignment_id).where(
            UserRoleAssignment.user_id == user_id,
            UserRoleAssignment.vendor_id == vendor_id,
            UserRoleAssignment.country_id == country_id,
            UserRoleAssignment.role_id == role.role_id,
            UserRoleAssignment.revoked_at.is_(None),
        )
        return self.db.scalar(statement)

    def _grant(
        self,
        role_code: str,
        user_id: UUID,
        vendor_id: UUID,
        country_id: UUID,
        actor_user_id: UUID,
    ) -> UUID:
        """Insert one vendor-scoped assignment and bump auth_version."""
        role = self._role(role_code)
        account = self._lock_account(user_id)
        account.auth_version += 1
        assignment_id = uuid4()
        self.db.add(
            UserRoleAssignment(
                assignment_id=assignment_id,
                user_id=user_id,
                role_id=role.role_id,
                scope_type=ScopeType.VENDOR,
                scope_id=vendor_id,
                country_id=country_id,
                vendor_id=vendor_id,
                created_by=actor_user_id,
                version=1,
            )
        )
        self.db.flush()
        return assignment_id

    def _role(self, code: str) -> Role:
        """Return one seeded role or fail closed."""
        role = self.db.scalar(select(Role).where(Role.code == code))
        if role is None:
            raise VendorGrantError("Vendor role is not seeded.")
        return role

    def _lock_account(self, user_id: UUID) -> UserAccount:
        """Lock one account before changing its auth version."""
        account = self.db.scalar(
            select(UserAccount).where(UserAccount.user_id == user_id).with_for_update()
        )
        if account is None:
            raise VendorGrantError("Account is unavailable.")
        return account
