"""The one set of rules every new password has to meet.

Used wherever a password is chosen: signup, reset, the account page, and the
admin console (for people and for admins). Rules follow NIST SP 800-63B:
length matters, forced character mixes don't, and passwords that are known
to be common or already leaked are refused.
"""

import hashlib
import logging

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

# Argon2 cost barely grows with length, but nobody needs more than this, and
# a cap keeps a megabyte "password" out of the hasher.
MAX_PASSWORD_LENGTH = 256

PWNED_RANGE_URL = "https://api.pwnedpasswords.com/range/"
PWNED_TIMEOUT_SECONDS = 3.0

# The most-used passwords that are long enough to pass the length rule on
# their own. Shorter ones are already refused by length. Compared lowercased.
COMMON_PASSWORDS = frozenset(
    {
        "password", "password1", "password12", "password123", "password1234",
        "passw0rd", "p@ssw0rd", "p@ssword", "p@ssword1", "p@ssw0rd123",
        "12345678", "123456789", "1234567890", "12345678910", "123456789012",
        "1234567890123", "11111111", "111111111111", "00000000", "000000000000",
        "87654321", "987654321", "0987654321", "qwertyuiop", "qwertyuiop123",
        "qwerty123", "qwerty1234", "qwerty123456", "1q2w3e4r", "1q2w3e4r5t",
        "1q2w3e4r5t6y", "1qaz2wsx", "1qaz2wsx3edc", "zaq12wsx", "asdfghjkl",
        "asdfghjkl123", "zxcvbnm123", "iloveyou", "iloveyou123", "sunshine",
        "princess", "football", "football123", "baseball", "superman",
        "trustno1", "welcome1", "welcome123", "welcome@123", "letmein1",
        "letmein123", "changeme", "changeme123", "administrator", "admin123",
        "admin1234", "admin@123", "administrator1", "starwars", "whatever",
        "computer", "internet", "michael1", "jennifer", "corvette",
        "mercedes", "abcdefgh", "abcd1234", "abcd12345", "abc123456",
        "abcdefg123", "aa123456", "a1b2c3d4", "a1b2c3d4e5", "q1w2e3r4",
        "q1w2e3r4t5", "passwordpassword", "mypassword", "mypassword1",
        "secret123", "secretpassword", "default123", "test1234", "test12345",
        "testtest", "testing123", "login123", "master123", "monkey123",
        "dragon123", "shadow123", "pokemon123", "freedom1", "qazwsxedc",
        "qazwsxedcrfv", "1234qwer", "qwer1234", "zxcvbnm1", "summer2024",
        "summer2025", "summer2026", "winter2025", "winter2026", "spring2026",
        "autumn2026", "january2026", "december2026",
    }
)


def _too_simple(password: str) -> bool:
    lowered = password.lower()
    if lowered in COMMON_PASSWORDS:
        return True
    # One character repeated ("aaaaaaaaaaaa") or a short block repeated
    # ("abcabcabcabc", "121212121212").
    for size in range(1, 5):
        block = lowered[:size]
        if len(lowered) >= size * 3 and block * (len(lowered) // size) + block[: len(lowered) % size] == lowered:
            return True
    # A straight run up or down the alphabet or digits ("123456789012" aside,
    # which is in the list): "abcdefghijkl", "987654321098".
    steps = {ord(b) - ord(a) for a, b in zip(lowered, lowered[1:])}
    return steps in ({1}, {-1})


def password_problem(password: str, *, email: str | None = None) -> str | None:
    """Why this password can't be used, or None if it is fine. Checks
    nothing over the network; see `check_new_password` for that."""
    minimum = get_settings().password_min_length
    if len(password) < minimum:
        return f"Password must be at least {minimum} characters"
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Password must be at most {MAX_PASSWORD_LENGTH} characters"
    if _too_simple(password):
        return "That password is too common. Choose something harder to guess"
    if email:
        lowered, address = password.lower(), email.strip().lower()
        if lowered in (address, address.split("@")[0]):
            return "Your password can't be your email address"
    return None


async def is_breached(password: str) -> bool:
    """Found in a known data breach, per Pwned Passwords. Only the first 5
    hex characters of the SHA-1 hash are sent, and the reply is padded so
    its size gives nothing away. If the service can't be reached the answer
    is "no": an outage there must not stop people signing up here."""
    digest = hashlib.sha1(password.encode()).hexdigest().upper()
    prefix, suffix = digest[:5], digest[5:]
    try:
        async with httpx.AsyncClient(timeout=PWNED_TIMEOUT_SECONDS) as client:
            response = await client.get(f"{PWNED_RANGE_URL}{prefix}", headers={"Add-Padding": "true"})
            response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("Pwned Passwords check skipped: %s", exc.__class__.__name__)
        return False
    for line in response.text.splitlines():
        candidate, _, count = line.partition(":")
        if candidate.strip() == suffix and count.strip() not in ("", "0"):
            return True
    return False


async def check_new_password(password: str, *, email: str | None = None) -> str | None:
    """Every rule for a new password, including the breach check when it is
    turned on. Returns the message to show, or None."""
    problem = password_problem(password, email=email)
    if problem:
        return problem
    if get_settings().password_breach_check and await is_breached(password):
        return "That password has appeared in a data breach. Choose a different one"
    return None
