"""Two-step sign-in with an authenticator app (TOTP), plus recovery codes.

Used for both people and admins. Each code works once: a code seen over
someone's shoulder can't be replayed in the same 30-second window.
"""

import hashlib
import io
import secrets
import time

import pyotp
import segno
from redis.asyncio import Redis

RECOVERY_CODE_COUNT = 10
SETUP_TTL_SECONDS = 10 * 60
USED_CODE_PREFIX = "totp_used:"
SETUP_PREFIX = "totp_setup:"


def generate_totp_secret() -> str:
    return pyotp.random_base32()


def verify_totp(secret: str, code: str) -> bool:
    return pyotp.TOTP(secret).verify(code, valid_window=1)


def provisioning_uri(secret: str, email: str, issuer: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=issuer)


def qr_svg(uri: str) -> str:
    """An inline SVG QR code for the authenticator app to scan."""
    out = io.BytesIO()
    segno.make(uri, error="m").save(out, kind="svg", scale=4, border=2, xmldecl=False, svgns=True)
    return out.getvalue().decode()


def _clean(code: str) -> str:
    return "".join(ch for ch in code if ch.isalnum()).upper()


def _hash_recovery(code: str) -> str:
    return hashlib.sha256(_clean(code).encode()).hexdigest()


def new_recovery_codes() -> tuple[list[str], list[str]]:
    """(codes to show once, hashes to store)."""
    codes = [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}-{secrets.token_hex(2)}".upper() for _ in range(RECOVERY_CODE_COUNT)]
    return codes, [_hash_recovery(c) for c in codes]


async def check_code(redis: Redis, owner: str, secret: str, code: str) -> bool:
    """A TOTP code for `owner`, accepted at most once."""
    code = _clean(code)
    if not code.isdigit() or not verify_totp(secret, code):
        return False
    # The window covers the previous, current and next 30-second step.
    step = int(time.time()) // 30
    key = f"{USED_CODE_PREFIX}{owner}:{code}"
    return bool(await redis.set(key, str(step), nx=True, ex=120))


def use_recovery_code(stored: list[str] | None, code: str) -> list[str] | None:
    """The remaining hashes after using `code`, or None if it isn't valid."""
    hashed = _hash_recovery(code)
    if not stored or hashed not in stored:
        return None
    return [h for h in stored if h != hashed]


async def start_setup(redis: Redis, owner: str) -> str:
    """A new secret, held until the first code confirms it."""
    secret = generate_totp_secret()
    await redis.set(f"{SETUP_PREFIX}{owner}", secret, ex=SETUP_TTL_SECONDS)
    return secret


async def pending_secret(redis: Redis, owner: str) -> str | None:
    return await redis.get(f"{SETUP_PREFIX}{owner}")


async def finish_setup(redis: Redis, owner: str) -> None:
    await redis.delete(f"{SETUP_PREFIX}{owner}")
