"""Generate disposable passwords for tests without committing credentials."""

from secrets import choice
from string import ascii_letters, ascii_lowercase, ascii_uppercase, digits


def make_test_password(length: int = 16) -> str:
    """Return a random test password covering each required character class."""
    required = (ascii_uppercase, ascii_lowercase, digits, "!@#%")
    prefix = "".join(choice(characters) for characters in required)
    return prefix + "".join(choice(ascii_letters + digits) for _ in range(length - len(prefix)))
