"""Apply the Country Admin invitation, evidence, and approval lifecycle."""

from datetime import timedelta
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

from app.core.auth_context import AuthContext
from app.core.identifiers import IdentifierValidationError, normalize_email, normalize_phone_e164
from app.core.security import generate_opaque_token
from app.modules.access.policies import ResourceScope
from app.modules.access.service import AssignmentService, GrantAssignment
from app.modules.access.types import ScopeType
from app.modules.admin.onboarding_evidence import (
    EvidenceUpload,
    OnboardingError,
    check_complete,
    open_document,
    seal,
    validate_upload,
)
from app.modules.admin.onboarding_policy import CountryAdminPolicy, CountryAdminPolicyUnavailable, load_country_admin_policy
from app.modules.admin.onboarding_repository import AdminApplication, AdminDecision, AdminEvidence, OnboardingRepository
from app.modules.admin.onboarding_schemas import (
    AppointmentRole,
    ApplicationDetail,
    ApplicationResponse,
    ApplicationStatus,
    CountryAdminOnboardingSession,
    InviteCountryAdminRequest,
    NomineeSessionResponse,
    ReviewCountryAdminRequest,
    ReviewDecision,
)
from app.modules.identity.application import IdentityApplication
from app.modules.identity.models import UserAccount
from app.modules.identity.notifications import StaffInvitationNotification
from app.modules.identity.types import AccountStatus, AuthPortal
from app.modules.market.repository import DatabaseCountryReader

_INVITATION_TTL = timedelta(hours=24)
_SESSION_TTL = timedelta(hours=1)
_EDITABLE = frozenset({ApplicationStatus.DRAFT, ApplicationStatus.CORRECTIONS_REQUIRED, ApplicationStatus.REJECTED})
_NOMINEE_ACCESS = _EDITABLE | {ApplicationStatus.SUBMITTED}


class OnboardingService:
    """Keep staff appointments out of normal IAM sessions until approval."""

    def __init__(
        self, repository: OnboardingRepository, identity: IdentityApplication,
        markets: DatabaseCountryReader, *, document_key: str | None,
        setup_url: str, production: bool,
    ) -> None:
        """Bind the services used by one appointment transaction."""
        self.repository = repository
        self.identity = identity
        self.markets = markets
        self.document_key = document_key
        self.setup_url = setup_url
        self.production = production

    def invite(self, actor: AuthContext, payload: InviteCountryAdminRequest) -> AdminApplication:
        """Create a pending staff identity and send its single-use setup link."""
        return self._invite(actor, payload, AppointmentRole.COUNTRY_ADMIN)

    def invite_staff(
        self, actor: AuthContext, payload: InviteCountryAdminRequest, role: AppointmentRole,
    ) -> AdminApplication:
        """Invite a nominee into a non-admin country staff role."""
        if role == AppointmentRole.COUNTRY_ADMIN:
            raise _bad_state("Country Admin invitations require a Super Admin.")
        return self._invite(actor, payload, role)

    def _invite(
        self, actor: AuthContext, payload: InviteCountryAdminRequest, role: AppointmentRole,
    ) -> AdminApplication:
        try:
            policy = load_country_admin_policy(self.markets, payload.country_code)
        except CountryAdminPolicyUnavailable:
            raise OnboardingError(409, "ADMIN_POLICY_UNAVAILABLE", "Activate a checklist for this market first.") from None
        country_id = self.markets.resolve_country(policy.country_code).country_id
        account = self._prepare_account(payload, role, country_id)
        now = self.identity.clock()
        application = AdminApplication(
            application_id=uuid4(), user_id=account.user_id,
            country_id=country_id, role_code=role,
            policy_id=policy.policy_id, policy_snapshot=policy.model_dump(mode="json"),
            status=ApplicationStatus.INVITED, invited_by=actor.user_id,
            invitation_expires_at=now + _INVITATION_TTL, created_at=now, updated_at=now,
            submission_revision=0,
        )
        self.repository.add(application)
        self._send_invitation(application, account)
        return application

    def resend(
        self, application_id: UUID, *, country_id: UUID | None = None,
        role: AppointmentRole | None = AppointmentRole.COUNTRY_ADMIN,
    ) -> AdminApplication:
        """Rotate an unaccepted invitation and invalidate its previous link."""
        row = self.get(application_id, lock=True, role=role, country_id=country_id)
        if row.status != ApplicationStatus.INVITED:
            raise _bad_state("Only unaccepted invitations can be resent.")
        if self.identity.clock() < row.updated_at + timedelta(seconds=60):
            raise OnboardingError(429, "ADMIN_INVITE_COOLDOWN", "Wait one minute before resending the invitation.")
        self._send_invitation(row, self._account(row))
        return row

    def accept(self, application_id: UUID, token: str, password: str) -> NomineeSessionResponse:
        """Consume the email token, set a password, and start restricted onboarding."""
        row = self.repository.application(application_id, lock=True)
        now = self.identity.clock()
        if (
            row is None or row.status != ApplicationStatus.INVITED or row.invitation_expires_at <= now
            or not self._verify_token(row.invitation_digest, "staff-invite", application_id, token)
        ):
            raise OnboardingError(401, "ADMIN_INVITATION_INVALID", "This link is invalid or expired. Ask for a new invitation.")
        account = self._account(row)
        account.password_hash = self.identity.passwords.hash_password(password)
        account.email_verified_at = now
        row.invitation_digest = None
        row.status = ApplicationStatus.DRAFT
        row.updated_at = now
        return self._start_session(row)

    def resume(self, account: UserAccount, country_id: UUID) -> CountryAdminOnboardingSession:
        """Resume a pending appointment after verifying staff credentials."""
        row = self.repository.for_user(account.user_id)
        if (
            account.portal != AuthPortal.STAFF or account.status != AccountStatus.PENDING
            or row is None or row.country_id != country_id or row.status not in _NOMINEE_ACCESS
            or account.auth_version != self.repository.account_auth_version(account.user_id)
        ):
            raise _session_invalid()
        session = self._start_session(row)
        return CountryAdminOnboardingSession(
            session_type="onboarding", application_status=ApplicationStatus(row.status), **session.model_dump(),
        )

    def nominee(self, token: str | None, *, lock: bool = False) -> AdminApplication:
        """Resolve only a current, restricted onboarding session."""
        if token is None or len(token) != 80 or token[36] != ".":
            raise _session_invalid()
        public_id, secret = token.split(".", 1)
        try:
            application_id = UUID(public_id)
        except ValueError:
            raise _session_invalid() from None
        row = self.repository.application(application_id, lock=lock)
        if (
            row is None or row.status not in _NOMINEE_ACCESS or row.session_expires_at is None
            or row.session_expires_at <= self.identity.clock()
            or not self._verify_token(row.session_digest, "staff-onboarding", application_id, secret)
        ):
            raise _session_invalid()
        return row

    def upload(self, row: AdminApplication, upload: EvidenceUpload) -> AdminEvidence:
        """Replace a draft document without modifying evidence already submitted."""
        _require_editable(row)
        now = self.identity.clock()
        validate_upload(upload, self.policy(row).checklist, now.date())
        revision = row.submission_revision + 1
        document = self.repository.evidence_for_code(row.application_id, upload.code, revision)
        if document is None:
            document = AdminEvidence(
                document_id=uuid4(), application_id=row.application_id, code=upload.code, revision=revision,
            )
            self.repository.add(document)
        document.ciphertext = seal(self.document_key, row.application_id, upload.code, "file", upload.content)
        document.number_ciphertext = seal(
            self.document_key, row.application_id, upload.code, "number", upload.document_number.encode(),
        ) if upload.document_number else None
        document.media_type = upload.media_type
        document.expires_on = upload.expires_on
        document.uploaded_at = now
        row.updated_at = now
        return document

    def submit(self, row: AdminApplication) -> None:
        """Freeze an evidence revision after validating the pinned checklist."""
        _require_editable(row)
        now = self.identity.clock()
        revision = row.submission_revision + 1
        documents = self.repository.evidence(row.application_id, revision)
        check_complete(self.policy(row).checklist, documents, now.date())
        if not any(item.revision == revision for item in documents):
            raise _bad_state("Upload the requested corrections before resubmitting.")
        row.status = ApplicationStatus.SUBMITTED
        row.submission_revision = revision
        row.updated_at = now

    def decide(
        self, actor: AuthContext, row: AdminApplication, payload: ReviewCountryAdminRequest,
        assignments: AssignmentService, step_up_token: str | None,
    ) -> None:
        """Record one decision and activate the scoped role atomically on approval."""
        if row.status != ApplicationStatus.SUBMITTED or row.submission_revision != payload.submission_revision:
            raise _bad_state("Refresh the application and review its currently submitted revision.")
        now = self.identity.clock()
        if payload.decision == ReviewDecision.APPROVED:
            self._activate(actor, row, assignments, step_up_token)
            row.session_digest = None
            row.session_expires_at = None
        row.status = payload.decision.value
        row.updated_at = now
        self.repository.add(AdminDecision(
            application_id=row.application_id, revision=row.submission_revision,
            decision=payload.decision.value, reason=payload.reason, decided_by=actor.user_id, decided_at=now,
        ))

    def get(
        self, application_id: UUID, *, lock: bool = False, country_id: UUID | None = None,
        role: AppointmentRole | None = AppointmentRole.COUNTRY_ADMIN,
    ) -> AdminApplication:
        """Load an appointment for a caller already authorized to review it."""
        row = self.repository.application(application_id, lock=lock)
        if row is None or (country_id is not None and row.country_id != country_id):
            raise OnboardingError(404, "ADMIN_APPLICATION_NOT_FOUND", "Staff application was not found.")
        if row.role_code != role and (role is not None or row.role_code == AppointmentRole.COUNTRY_ADMIN):
            raise OnboardingError(404, "ADMIN_APPLICATION_NOT_FOUND", "Staff application was not found.")
        return row

    def policy(self, row: AdminApplication) -> CountryAdminPolicy:
        """Read the exact policy version captured when this candidate was invited."""
        return CountryAdminPolicy.model_validate(row.policy_snapshot)

    def summary(self, row: AdminApplication) -> ApplicationResponse:
        """Project safe status fields without invitation tokens or document values."""
        account = self._account(row)
        return ApplicationResponse(
            application_id=row.application_id, user_id=row.user_id, country_code=self.policy(row).country_code,
            role_code=AppointmentRole(row.role_code),
            first_name=account.first_name, last_name=account.last_name, email=account.email,
            phone_e164=account.phone_e164, status=ApplicationStatus(row.status),
            submission_revision=row.submission_revision, invitation_expires_at=row.invitation_expires_at,
            created_at=row.created_at, updated_at=row.updated_at,
        )

    def detail(self, row: AdminApplication, *, nominee: bool = False) -> ApplicationDetail:
        """Show the candidate's draft or the reviewer's most recently submitted revision."""
        revision = row.submission_revision + int(nominee and row.status in _EDITABLE)
        return ApplicationDetail.model_validate({
            **self.summary(row).model_dump(), "policy": self.policy(row),
            "documents": self.repository.evidence(row.application_id, revision),
            "decisions": self.repository.decisions(row.application_id),
        })

    def list(
        self, country_code: str | None, status: ApplicationStatus | None, limit: int, offset: int,
        *, role: AppointmentRole | None = AppointmentRole.COUNTRY_ADMIN,
    ) -> list[ApplicationResponse]:
        """Return a review queue filtered by market and application status."""
        try:
            country_id = self.markets.resolve_country(country_code).country_id if country_code else None
        except KeyError:
            raise OnboardingError(404, "ADMIN_MARKET_NOT_FOUND", "The selected market was not found.") from None
        return [
            self.summary(row)
            for row in self.repository.list_applications(role, country_id, status, limit, offset)
        ]

    def document(
        self, application_id: UUID, document_id: UUID, *, country_id: UUID | None = None,
        role: AppointmentRole | None = AppointmentRole.COUNTRY_ADMIN,
    ) -> tuple[str, bytes]:
        """Read only submitted private evidence for the selected application."""
        row = self.get(application_id, role=role, country_id=country_id)
        document = self.repository.document(application_id, document_id)
        if document is None or document.revision > row.submission_revision:
            raise OnboardingError(404, "ADMIN_DOCUMENT_NOT_FOUND", "Submitted evidence was not found.")
        return document.media_type, open_document(self.document_key, document)

    def _activate(
        self, actor: AuthContext, row: AdminApplication, assignments: AssignmentService, step_up_token: str | None,
    ) -> None:
        if not step_up_token:
            raise OnboardingError(422, "ADMIN_STEP_UP_REQUIRED", "Provide a fresh X-Step-Up-Grant to approve.")
        country = self.markets.resolve_country(self.policy(row).country_code)
        if country.status != "ACTIVE":
            raise _bad_state("This market is no longer active.")
        documents = self.repository.evidence(row.application_id, row.submission_revision)
        check_complete(self.policy(row).checklist, documents, self.identity.clock().date())
        account = self._account(row)
        if account.status != AccountStatus.PENDING or not account.password_hash or not account.email_verified_at:
            raise _bad_state("The nominee must complete email and password setup before approval.")
        account.status = AccountStatus.ACTIVE
        self.identity.accounts.flush()
        command = GrantAssignment(
            actor=actor, target_user_id=row.user_id, role_code=row.role_code,
            scope=ResourceScope(ScopeType.COUNTRY, row.country_id, row.country_id, None),
            valid_from=None, valid_to=None, step_up_token=step_up_token,
        )
        if row.role_code != AppointmentRole.COUNTRY_ADMIN:
            assignments.grant_onboarded_country_staff(command)
        else:
            assignments.grant_assignment(command)

    def _prepare_account(
        self, payload: InviteCountryAdminRequest, role: AppointmentRole, country_id: UUID,
    ) -> UserAccount:
        try:
            email = normalize_email(str(payload.email))
            phone = normalize_phone_e164(payload.phone_e164)
        except IdentifierValidationError as exc:
            raise OnboardingError(422, "ADMIN_CONTACT_INVALID", str(exc)) from None
        account = self.identity.accounts.get_by_email(email, portal=AuthPortal.STAFF)
        owner = self.identity.accounts.get_by_phone(phone, portal=AuthPortal.STAFF)
        if owner is not None and (account is None or owner.user_id != account.user_id):
            raise _staff_conflict()
        if account is not None:
            previous = self.repository.for_user(account.user_id)
            if (
                previous is None or previous.status != ApplicationStatus.REJECTED
                or account.status != AccountStatus.PENDING
                or ((role == AppointmentRole.COUNTRY_ADMIN) != (previous.role_code == AppointmentRole.COUNTRY_ADMIN))
                or (role != AppointmentRole.COUNTRY_ADMIN and previous.country_id != country_id)
            ):
                raise _staff_conflict()
            previous.session_digest = None
            previous.session_expires_at = None
            account.auth_version += 1
        else:
            account = UserAccount(user_id=uuid4(), email=email, portal=AuthPortal.STAFF)
            self.identity.accounts.add(account)
        account.status = AccountStatus.PENDING
        account.first_name = payload.first_name
        account.last_name = payload.last_name
        account.phone_e164 = phone
        account.password_hash = None
        account.email_verified_at = None
        account.phone_verified_at = None
        self.identity.accounts.flush()
        return account

    def replace_staff_role(
        self, actor: AuthContext, row: AdminApplication, new_role: AppointmentRole, reason: str,
        assignments: AssignmentService, step_up_token: str,
    ) -> None:
        """Replace an approved non-admin appointment role without reopening evidence."""
        if (
            row.status != ApplicationStatus.APPROVED or actor.user_id == row.user_id
            or AppointmentRole.COUNTRY_ADMIN in {row.role_code, new_role}
        ):
            raise _bad_state("Only approved country staff appointments can change roles.")
        command = GrantAssignment(
            actor=actor, target_user_id=row.user_id, role_code=new_role,
            scope=ResourceScope(ScopeType.COUNTRY, row.country_id, row.country_id, None),
            valid_from=None, valid_to=None, step_up_token=step_up_token,
        )
        assignments.replace_onboarded_country_staff_role(command, row.role_code, reason)
        row.role_code = new_role
        row.updated_at = self.identity.clock()

    def _send_invitation(self, row: AdminApplication, account: UserAccount) -> None:
        sender = getattr(self.identity.notifications, "send_staff_invitation", None)
        parts = urlsplit(self.setup_url)
        valid_scheme = parts.scheme == "https" or (not self.production and parts.scheme == "http")
        if not callable(sender) or not valid_scheme or not parts.hostname or parts.username or not account.email:
            raise OnboardingError(503, "ADMIN_INVITE_UNAVAILABLE", "Staff invitation email is not configured.")
        now = self.identity.clock()
        secret = generate_opaque_token()
        row.invitation_digest = self.identity.digests.digest("staff-invite", str(row.application_id), secret)
        row.invitation_expires_at = now + _INVITATION_TTL
        row.updated_at = now
        fragment = urlencode({"application_id": row.application_id, "invitation_token": secret})
        link = urlunsplit(parts._replace(fragment=fragment))
        self.identity.accounts.flush()
        try:
            sender(StaffInvitationNotification(account.email, link))
        except (OSError, RuntimeError):
            raise OnboardingError(503, "ADMIN_INVITE_UNAVAILABLE", "The invitation could not be sent. Try again.") from None

    def _account(self, row: AdminApplication) -> UserAccount:
        account = self.identity.accounts.get_by_id(row.user_id)
        if account is None or account.portal != AuthPortal.STAFF:
            raise OnboardingError(409, "ADMIN_STAFF_UNAVAILABLE", "The staff account is unavailable.")
        return account

    def _start_session(self, row: AdminApplication) -> NomineeSessionResponse:
        secret = generate_opaque_token()
        expires = self.identity.clock() + _SESSION_TTL
        row.session_digest = self.identity.digests.digest("staff-onboarding", str(row.application_id), secret)
        row.session_expires_at = expires
        return NomineeSessionResponse(
            onboarding_token=f"{row.application_id}.{secret}", expires_at=expires, application_id=row.application_id,
        )

    def _verify_token(self, digest: str | None, purpose: str, application_id: UUID, secret: str) -> bool:
        return bool(digest and self.identity.digests.verify(digest, purpose, str(application_id), secret))


def _session_invalid() -> OnboardingError:
    return OnboardingError(401, "ADMIN_ONBOARDING_SESSION_INVALID", "Sign in to Country Admin onboarding again.")


def _bad_state(message: str) -> OnboardingError:
    return OnboardingError(409, "ADMIN_APPLICATION_STATE_CONFLICT", message)


def _staff_conflict() -> OnboardingError:
    return OnboardingError(409, "ADMIN_STAFF_ALREADY_EXISTS", "This contact already belongs to a staff account.")


def _require_editable(row: AdminApplication) -> None:
    if row.status not in _EDITABLE:
        raise _bad_state("Documents can be changed before submission, after rejection, or when corrections are requested.")
