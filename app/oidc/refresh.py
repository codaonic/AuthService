import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import RefreshToken
from app.oidc.errors import Refused
from app.oidc.tokens import app_ttl

REFRESH_KEY_PREFIX = "refresh:"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def issue_refresh_token(
    db: AsyncSession,
    redis: Redis,
    user_id: str,
    client_id: str,
    resource: str,
    scope: str = "",
    rotated_from: str | None = None,
    auth_time: int | None = None,
    max_age: int | None = None,
    sid: str | None = None,
    ttl: int | None = None,
) -> str:
    """`ttl` is the application's own refresh-token lifetime, if it has one.
    `auth_time` + `max_age` cap the token at the application's sign-in
    timeout: it expires `max_age` seconds after the user authenticated, no
    matter how many times it is rotated in between.
    """
    settings = get_settings()
    token = secrets.token_urlsafe(48)
    token_hash = _hash_token(token)
    now = datetime.now(timezone.utc)
    ttl = app_ttl(ttl, settings.refresh_token_ttl_seconds)
    if auth_time and max_age:
        ttl = max(1, min(ttl, auth_time + max_age - round(now.timestamp())))
    expires_at = now + timedelta(seconds=ttl)

    row = RefreshToken(
        user_id=user_id,
        client_id=client_id,
        resource_id=resource,
        scope=scope,
        token_hash=token_hash,
        rotated_from=rotated_from,
        expires_at=expires_at,
        auth_time=auth_time,
        sid=sid,
    )
    db.add(row)
    await db.commit()

    async with redis.pipeline(transaction=True) as pipe:
        pipe.hset(
            f"{REFRESH_KEY_PREFIX}{token_hash}",
            mapping={
                "user_id": user_id,
                "client_id": client_id,
                "resource": resource,
                "scope": scope,
                "row_id": str(row.id),
                "auth_time": str(auth_time or ""),
                "sid": sid or "",
            },
        )
        pipe.expire(f"{REFRESH_KEY_PREFIX}{token_hash}", ttl)
        await pipe.execute()
    return token


async def _claim_from_database(db: AsyncSession, token_hash: str, client_id: str) -> dict | None:
    """Use up a live token straight from Postgres, once even under a race."""
    row = (await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if row is None or row.revoked_at is not None or row.client_id != client_id:
        return None
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    if expires <= now:
        return None
    claimed = await db.execute(
        update(RefreshToken).where(RefreshToken.id == row.id, RefreshToken.revoked_at.is_(None)).values(revoked_at=now)
    )
    await db.commit()
    if claimed.rowcount != 1:
        return None
    return {
        "user_id": row.user_id,
        "client_id": row.client_id,
        "resource": row.resource_id,
        "scope": row.scope or "",
        "row_id": str(row.id),
        "auth_time": str(row.auth_time or ""),
        "sid": row.sid or "",
    }


REPLAY_GRACE_SECONDS = 10


async def _treat_replay_as_theft(db: AsyncSession, redis: Redis, token_hash: str, client_id: str) -> None:
    """A refresh token that was already used (or revoked) is being presented
    again: either a thief or the real app is holding a stale copy. End that
    app's sign-in for the person so the stolen copy stops working. A retry
    within a few seconds is let through as an honest network repeat."""
    from app.audit import log_event

    row = (await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))).scalar_one_or_none()
    if row is None or row.client_id != client_id or row.revoked_at is None:
        return
    if (datetime.now(timezone.utc) - row.revoked_at.replace(tzinfo=row.revoked_at.tzinfo or timezone.utc)).total_seconds() < REPLAY_GRACE_SECONDS:
        return
    await revoke_all_refresh_tokens_for_user(db, redis, row.user_id, client_id)
    log_event("refresh_token_reuse", level=30, client_id=client_id, user_id=row.user_id)


async def validate_and_rotate_refresh_token(
    db: AsyncSession, redis: Redis, refresh_token: str, client_id: str
) -> dict:
    token_hash = _hash_token(refresh_token)
    key = f"{REFRESH_KEY_PREFIX}{token_hash}"
    # Read and delete in one step: a refresh token is single-use, even when
    # two requests race with it.
    async with redis.pipeline(transaction=True) as pipe:
        data, _ = await pipe.hgetall(key).delete(key).execute()
    if data:
        if data["client_id"] != client_id:
            raise Refused("invalid_grant", "refresh token was issued to another application")
        # Postgres is the record: claim the row there too, only if it is
        # still live. Otherwise a second request that missed Redis could
        # claim it from Postgres in the meantime and both would succeed --
        # and a Redis copy whose row was deleted (its app deleted) must not
        # come back to life.
        claimed = await db.execute(
            update(RefreshToken)
            .where(RefreshToken.id == uuid.UUID(data["row_id"]), RefreshToken.revoked_at.is_(None))
            .values(revoked_at=datetime.now(timezone.utc))
        )
        await db.commit()
        if claimed.rowcount != 1:
            await _treat_replay_as_theft(db, redis, token_hash, client_id)
            raise Refused("invalid_grant", "refresh token already used or revoked (a reuse more than a few seconds later ends the sign-in)")
    else:
        # Redis may have lost it (restart without persistence): Postgres
        # holds every live token too.
        data = await _claim_from_database(db, token_hash, client_id)
    if not data:
        await _treat_replay_as_theft(db, redis, token_hash, client_id)
        raise Refused("invalid_grant", "refresh token unknown, expired, already used or revoked")

    return {
        "user_id": data["user_id"],
        "resource": data["resource"],
        "scope": data.get("scope", ""),
        "row_id": data["row_id"],
        "auth_time": int(data["auth_time"]) if data.get("auth_time") else None,
        "sid": data.get("sid") or None,
    }


async def _live_row(db: AsyncSession, token_hash: str) -> RefreshToken | None:
    row = (await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        return None
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    return row if expires > datetime.now(timezone.utc) else None


async def refresh_token_owner(db: AsyncSession, redis: Redis, refresh_token: str, client_id: str) -> str | None:
    """The user a live refresh token belongs to, if it was issued to `client_id`.
    Falls back to Postgres, as redemption does, when Redis has lost its copy."""
    token_hash = _hash_token(refresh_token)
    data = await redis.hgetall(f"{REFRESH_KEY_PREFIX}{token_hash}")
    if data:
        return data["user_id"] if data["client_id"] == client_id else None
    row = await _live_row(db, token_hash)
    if row is None or row.client_id != client_id:
        return None
    return str(row.user_id)


async def revoke_refresh_token(db: AsyncSession, redis: Redis, refresh_token: str, client_id: str | None = None) -> None:
    """With `client_id`, only a token issued to that app is revoked (RFC 7009:
    an app may revoke only its own tokens)."""
    token_hash = _hash_token(refresh_token)
    key = f"{REFRESH_KEY_PREFIX}{token_hash}"
    # Look it up in Postgres -- the record redemption falls back to -- so a
    # revocation still sticks when Redis has lost its copy.
    row = (await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))).scalar_one_or_none()
    if row is None:
        await redis.delete(key)
        return
    if client_id is not None and row.client_id != client_id:
        return
    await redis.delete(key)
    if row.revoked_at is None:
        row.revoked_at = datetime.now(timezone.utc)
        await db.commit()


async def revoke_all_refresh_tokens_for_user(
    db: AsyncSession,
    redis: Redis,
    user_id: str,
    client_id: str | None = None,
    *,
    sid: str | None = None,
    notify_apps: bool = True,
) -> None:
    """End a person's sign-in to one app (`client_id`) or to every app: their
    refresh tokens stop working, access tokens already handed out stop
    passing /introspect and /userinfo, and each affected app that has a
    back-channel logout URL is told so it can end its own session.

    Used for logout, an admin signing someone out, disabling an account, a
    password reset, losing access, and a stolen refresh token being reused.
    """
    from app.oidc import backchannel
    from app.oidc.access_tokens import cut_off_tokens

    await cut_off_tokens(redis, str(user_id), client_id)
    query = select(RefreshToken).where(RefreshToken.user_id == str(user_id), RefreshToken.revoked_at.is_(None))
    if client_id is not None:
        query = query.where(RefreshToken.client_id == client_id)
    rows = (await db.execute(query)).scalars().all()

    if rows:
        now = datetime.now(timezone.utc)
        for row in rows:
            row.revoked_at = now
        await db.commit()
        await redis.delete(*(f"{REFRESH_KEY_PREFIX}{row.token_hash}" for row in rows))

    if notify_apps:
        # The apps they were actually signed in to (or the one named).
        apps = {row.client_id for row in rows} | ({client_id} if client_id else set())
        await backchannel.notify(db, str(user_id), apps, sid=sid)
