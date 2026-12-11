"""Deleting a person's account: by an admin, or by the person themselves
(required by Google Play and the App Store for any app that lets people
create an account)."""

import uuid

from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.sessions import revoke_all_sessions_for_user
from app.db.models import (
    Client,
    ClientAccessGrant,
    Consent,
    TeamMember,
    User,
    UserRoleAssignment,
    WebAuthnCredential,
)


async def group_client_ids(db: AsyncSession, user: User) -> set[str]:
    """Every application this person's account works in."""
    pool_id = await db.scalar(select(Client.user_pool_id).where(Client.client_id == user.client_id))
    if pool_id is None:
        return {user.client_id}
    rows = await db.execute(select(Client.client_id).where(Client.user_pool_id == pool_id))
    return {client_id for (client_id,) in rows.all()}


async def hard_delete_user(db: AsyncSession, redis: Redis, user: User, *, notify_apps: bool = False) -> None:
    """Remove the account and everything pointing at it, and end its
    sessions and tokens. With `notify_apps`, every application in the group
    that has a back-channel logout URL is told (with the person's `sub`), so
    it can delete its own copy of their data. Commit is left to the caller."""
    from app.oidc import backchannel
    from app.oidc.refresh import revoke_all_refresh_tokens_for_user

    uid = user.id
    apps = await group_client_ids(db, user) if notify_apps else set()
    for model, col in [
        (UserRoleAssignment, UserRoleAssignment.user_id),
        (ClientAccessGrant, ClientAccessGrant.user_id),
        (TeamMember, TeamMember.user_id),
        (Consent, Consent.user_id),
        (WebAuthnCredential, WebAuthnCredential.user_id),
    ]:
        await db.execute(delete(model).where(col == uid))
    await revoke_all_sessions_for_user(redis, str(uid))
    await revoke_all_refresh_tokens_for_user(db, redis, str(uid), notify_apps=False)
    if apps:
        await backchannel.notify(db, str(uid), apps)
    await db.delete(user)


async def load_user(db: AsyncSession, user_id: str) -> User | None:
    try:
        return await db.get(User, uuid.UUID(user_id))
    except ValueError:
        return None
