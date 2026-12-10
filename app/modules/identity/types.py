"""Define stable identity domain value types."""

from enum import StrEnum


class AccountStatus(StrEnum):
    """Represent the lifecycle state of a user account."""

    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    CLOSED = "CLOSED"


class AuthProvider(StrEnum):
    """Represent a linked authentication provider."""

    LOCAL = "LOCAL"
    GOOGLE = "GOOGLE"
    APPLE = "APPLE"


class OtpChannel(StrEnum):
    """Represent an OTP delivery channel."""

    EMAIL = "EMAIL"
    SMS = "SMS"


class OtpPurpose(StrEnum):
    """Represent an OTP challenge purpose."""

    REGISTER = "REGISTER"
    LOGIN = "LOGIN"
    RESET = "RESET"
    VERIFY_EMAIL = "VERIFY_EMAIL"
    VERIFY_PHONE = "VERIFY_PHONE"
    STEP_UP = "STEP_UP"
    DATA_EXPORT = "DATA_EXPORT"
    VENDOR_REGISTER = "VENDOR_REGISTER"
    VENDOR_RESET = "VENDOR_RESET"


class AuthPortal(StrEnum):
    """Distinguish independent customer, seller, and staff identities."""

    CUSTOMER = "customer"
    VENDOR = "vendor"
    STAFF = "staff"

    @property
    def registration_purpose(self) -> OtpPurpose:
        """Return the persisted purpose for this portal's registration challenges."""
        return OtpPurpose.VENDOR_REGISTER if self is AuthPortal.VENDOR else OtpPurpose.REGISTER

    @property
    def reset_purpose(self) -> OtpPurpose:
        """Return the persisted purpose for this portal's recovery challenges."""
        return OtpPurpose.VENDOR_RESET if self is AuthPortal.VENDOR else OtpPurpose.RESET

    @property
    def reset_action(self) -> str:
        """Return the grant scope for this portal's password reset."""
        return "vendor.password.reset" if self is AuthPortal.VENDOR else "password.reset"


class GrantPurpose(StrEnum):
    """Represent a single-use authorization purpose."""

    RESET_PASSWORD = "RESET_PASSWORD"
    STEP_UP = "STEP_UP"
    CHANGE_EMAIL = "CHANGE_EMAIL"
    CHANGE_PHONE = "CHANGE_PHONE"
    CLOSE_ACCOUNT = "CLOSE_ACCOUNT"
    DATA_EXPORT = "DATA_EXPORT"
    DOWNLOAD_EXPORT = "DOWNLOAD_EXPORT"
