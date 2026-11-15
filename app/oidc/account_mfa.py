"""Two-step sign-in, set up by people themselves on /account."""

from fastapi import APIRouter, Depends, Form, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import client_ip, log_event
from app.auth import mfa
from app.auth.lockout import login_locked, record_login_failure
from app.auth.passwords import verify_password_async
from app.config import get_settings
from app.db.models import User
from app.db.redis_client import get_redis
from app.db.session import get_db

router = APIRouter()


def _owner(user: User) -> str:
    return f"user:{user.id}"


async def setup_context(redis: Redis, user: User) -> dict:
    """What the account page shows for two-step sign-in."""
    pending = None if user.mfa_secret else await mfa.pending_secret(redis, _owner(user))
    context = {"mfa_enabled": bool(user.mfa_secret), "recovery_left": len(user.mfa_recovery_codes or [])}
    if pending:
        uri = mfa.provisioning_uri(pending, user.email, get_settings().webauthn_rp_name)
        context["mfa_setup"] = {"qr": mfa.qr_svg(uri), "secret": pending}
    return context


async def _page(request: Request, db: AsyncSession, redis: Redis, user: User, **extra):
    from app.oidc.webauthn import _account_context, templates

    ctx = await _account_context(request, db, redis, user, **extra)
    status = 400 if extra.get("error") else 200
    return templates.TemplateResponse(request, "account.html", ctx, status_code=status)


async def _password_ok(request: Request, redis: Redis, user: User, password: str) -> bool:
    if await login_locked(redis, user.email, client_ip(request)):
        return False
    if await verify_password_async(password, user.password_hash):
        return True
    await record_login_failure(redis, user.email, client_ip(request))
    return False


async def _me(request: Request, db: AsyncSession, redis: Redis) -> User:
    from app.oidc.account_apps import _me as current

    return await current(request, db, redis)


@router.post("/account/mfa/setup")
async def start(
    request: Request,
    current_password: str = Form(...),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    user = await _me(request, db, redis)
    if user.mfa_secret:
        return await _page(request, db, redis, user, error="Two-step sign-in is already on.")
    if not await _password_ok(request, redis, user, current_password):
        return await _page(request, db, redis, user, error="Your current password is incorrect.")
    await mfa.start_setup(redis, _owner(user))
    return await _page(request, db, redis, user)


@router.post("/account/mfa/enable")
async def enable(
    request: Request,
    code: str = Form(...),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    user = await _me(request, db, redis)
    secret = await mfa.pending_secret(redis, _owner(user))
    if user.mfa_secret or not secret:
        return await _page(request, db, redis, user, error="Start the setup again.")
    if not await mfa.check_code(redis, _owner(user), secret, code):
        await record_login_failure(redis, user.email, client_ip(request))
        return await _page(request, db, redis, user, error="That code didn't match. Try the newest one.")
    codes, hashes = mfa.new_recovery_codes()
    user.mfa_secret, user.mfa_recovery_codes = secret, hashes
    await db.commit()
    await mfa.finish_setup(redis, _owner(user))
    log_event("mfa_enabled", user_id=str(user.id), ip=client_ip(request))
    return await _page(request, db, redis, user, success="Two-step sign-in is on.", recovery_codes=codes)


@router.post("/account/mfa/disable")
async def disable(
    request: Request,
    current_password: str = Form(...),
    code: str = Form(...),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    from app.oidc.authorize import second_factor_ok

    user = await _me(request, db, redis)
    if not user.mfa_secret:
        return await _page(request, db, redis, user)
    if not await _password_ok(request, redis, user, current_password):
        return await _page(request, db, redis, user, error="Your current password is incorrect.")
    if not await second_factor_ok(db, redis, user, code):
        await record_login_failure(redis, user.email, client_ip(request))
        return await _page(request, db, redis, user, error="That code didn't match.")
    user.mfa_secret, user.mfa_recovery_codes = None, None
    await db.commit()
    log_event("mfa_disabled", user_id=str(user.id), ip=client_ip(request))
    return await _page(request, db, redis, user, success="Two-step sign-in is off.")


@router.post("/account/mfa/recovery-codes")
async def new_recovery_codes(
    request: Request,
    current_password: str = Form(...),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    user = await _me(request, db, redis)
    if not user.mfa_secret:
        return await _page(request, db, redis, user)
    if not await _password_ok(request, redis, user, current_password):
        return await _page(request, db, redis, user, error="Your current password is incorrect.")
    codes, hashes = mfa.new_recovery_codes()
    user.mfa_recovery_codes = hashes
    await db.commit()
    log_event("mfa_recovery_codes_renewed", user_id=str(user.id), ip=client_ip(request))
    return await _page(request, db, redis, user, success="New recovery codes. The old ones no longer work.", recovery_codes=codes)
