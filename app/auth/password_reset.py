import hashlib
import json
import secrets

from redis.asyncio import Redis

from app.config import get_settings

PASSWORD_RESET_PREFIX = "password_reset:"
EMAIL_VERIFY_PREFIX = "email_verify:"
# Per-user index of outstanding tokens, so they can all be cancelled at once
# (after a reset, a password change, or an email change).
_USER_INDEX = "user:"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _normalize(email: str) -> str:
    return (email or "").strip().lower()


async def _create(redis: Redis, prefix: str, user_id: str, email: str, ttl: int) -> str:
    """A single-use token bound to one user *and* the address it is sent to:
    once the account's email changes, a link mailed to the old address stops
    working."""
    token = secrets.token_urlsafe(32)
    key = f"{prefix}{_hash_token(token)}"
    index = f"{prefix}{_USER_INDEX}{user_id}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.set(key, json.dumps({"user_id": user_id, "email": _normalize(email)}), ex=ttl)
        pipe.sadd(index, key)
        pipe.expire(index, ttl)
        await pipe.execute()
    return token


async def _consume(redis: Redis, prefix: str, token: str) -> tuple[str, str] | None:
    """Atomically take the token (so two submits can't both use it) and
    return (user_id, email it was issued for)."""
    raw = await redis.getdel(f"{prefix}{_hash_token(token)}")
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        return data["user_id"], data["email"]
    except (ValueError, KeyError, TypeError):
        # Tokens issued before this format carried no email; they can't be
        # tied to an address, so they no longer work.
        return None


def token_matches_email(issued_for: str, current_email: str) -> bool:
    return bool(issued_for) and issued_for == _normalize(current_email)


async def create_password_reset_token(redis: Redis, user_id: str, email: str) -> str:
    return await _create(redis, PASSWORD_RESET_PREFIX, user_id, email, get_settings().password_reset_ttl_seconds)


async def consume_password_reset_token(redis: Redis, token: str) -> tuple[str, str] | None:
    return await _consume(redis, PASSWORD_RESET_PREFIX, token)


async def create_email_verification_token(redis: Redis, user_id: str, email: str) -> str:
    return await _create(redis, EMAIL_VERIFY_PREFIX, user_id, email, get_settings().email_verification_ttl_seconds)


async def consume_email_verification_token(redis: Redis, token: str) -> tuple[str, str] | None:
    return await _consume(redis, EMAIL_VERIFY_PREFIX, token)


async def revoke_recovery_tokens(redis: Redis, user_id: str, *, verification: bool = True) -> None:
    """Cancel every outstanding reset link (and, unless told otherwise, every
    verification link) for this user."""
    prefixes = [PASSWORD_RESET_PREFIX] + ([EMAIL_VERIFY_PREFIX] if verification else [])
    for prefix in prefixes:
        index = f"{prefix}{_USER_INDEX}{user_id}"
        keys = await redis.smembers(index)
        if keys:
            await redis.delete(*keys)
        await redis.delete(index)


ACCOUNT_DELETE_PREFIX = "account_delete:"


async def create_account_deletion_token(redis: Redis, user_id: str, email: str) -> str:
    """For deleting an account from a link, by someone who isn't signed in
    (the web page app stores require). Same lifetime as a reset link."""
    return await _create(redis, ACCOUNT_DELETE_PREFIX, user_id, email, get_settings().password_reset_ttl_seconds)


async def consume_account_deletion_token(redis: Redis, token: str) -> tuple[str, str] | None:
    return await _consume(redis, ACCOUNT_DELETE_PREFIX, token)


async def peek_account_deletion_token(redis: Redis, token: str) -> tuple[str, str] | None:
    """Read without using it up: the confirmation page shows whose account
    it is before the person presses Delete."""
    raw = await redis.get(f"{ACCOUNT_DELETE_PREFIX}{_hash_token(token)}")
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        return data["user_id"], data["email"]
    except (ValueError, KeyError, TypeError):
        return None
