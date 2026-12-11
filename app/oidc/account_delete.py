"""People deleting their own account.

Google Play and the App Store require an app that lets people create an
account to also let them delete it: inside the app (the app opens
/account/delete in the system browser), and, for Google Play, from a web
page that works without the app (enter the email, confirm from a link).
"""

import uuid

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import client_ip, log_event
from app.auth.account_deletion import group_client_ids, hard_delete_user, load_user
from app.auth.identity import normalize_email
from app.auth.lockout import login_locked, record_login_failure
from app.auth.password_reset import (
    consume_account_deletion_token,
    create_account_deletion_token,
    peek_account_deletion_token,
    token_matches_email,
)
from app.auth.passwords import verify_password_async
from app.auth.sessions import get_session_user
from app.config import get_settings
from app.db.models import Client, User
from app.db.redis_client import get_redis
from app.db.session import get_db
from app.db.tenant import bypass_tenant_rls
from app.email import release_held_link, send_account_deletion_email
from app.middleware.rate_limit import limiter
from app.oidc.authorize import asset_version

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
templates.env.globals["asset_version"] = asset_version


def _page(request: Request, status_code: int = 200, **ctx) -> HTMLResponse:
    ctx.setdefault("error", None)
    return templates.TemplateResponse(request, "account_delete.html", ctx, status_code=status_code)


async def _signed_in_user(request: Request, db: AsyncSession, redis: Redis) -> User | None:
    user_id = await get_session_user(redis, request.cookies.get(get_settings().session_cookie_name))
    if user_id is None:
        return None
    # Authorized by the session cookie; no client or group is in scope here.
    await bypass_tenant_rls(db)
    return await db.get(User, uuid.UUID(user_id))


async def _app_names(db: AsyncSession, user: User) -> list[str]:
    ids = await group_client_ids(db, user)
    rows = await db.execute(select(Client.client_id, Client.client_name).where(Client.client_id.in_(ids)))
    return sorted(name or client_id for client_id, name in rows.all())


async def _delete(request: Request, db: AsyncSession, redis: Redis, user: User, how: str) -> HTMLResponse:
    user_id, email, client_id = str(user.id), user.email, user.client_id
    await hard_delete_user(db, redis, user, notify_apps=True)
    await db.commit()
    log_event("account_deleted", user_id=user_id, email=email, client_id=client_id, by=how, ip=client_ip(request))
    response = _page(request, state="done")
    response.delete_cookie(get_settings().session_cookie_name)
    return response


@router.get("/account/delete")
async def delete_page(request: Request, db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis)):
    user = await _signed_in_user(request, db, redis)
    if user is None:
        return _page(request, state="request")
    return _page(request, state="signed_in", email=user.email, apps=await _app_names(db, user))


@router.post("/account/delete")
@limiter.limit(get_settings().rate_limit_login)
async def delete_signed_in(
    request: Request,
    password: str = Form(""),
    confirm: str = Form(""),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    user = await _signed_in_user(request, db, redis)
    if user is None:
        return _page(request, state="request", error="You're not signed in any more. Ask for a link by email instead.")

    async def error(message: str, status_code: int = 400):
        return _page(request, status_code, state="signed_in", email=user.email, apps=await _app_names(db, user), error=message)

    # A session alone must not be enough to destroy an account: the
    # password is asked again, and wrong guesses count toward the lockout.
    if await login_locked(redis, user.email, client_ip(request)):
        return await error("Too many attempts. Try again in a few minutes.", 429)
    if not await verify_password_async(password, user.password_hash):
        await record_login_failure(redis, user.email, client_ip(request))
        return await error("That password is incorrect.")
    if confirm != "yes":
        return await error("Tick the box to confirm.")
    return await _delete(request, db, redis, user, "self")


@router.post("/account/delete/request")
@limiter.limit(get_settings().rate_limit_forgot_password)
async def delete_request(
    request: Request,
    email: str = Form(""),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    # The same address can have an account in more than one group: each gets
    # its own link, and the page names the applications it belongs to.
    await bypass_tenant_rls(db)
    wanted = normalize_email(email)
    if wanted:
        users = (await db.execute(select(User).where(User.email == wanted, User.status == "active"))).scalars().all()
        for user in users:
            token = await create_account_deletion_token(redis, str(user.id), user.email)
            await send_account_deletion_email(redis, user.email, token)
            log_event("account_deletion_requested", user_id=str(user.id), client_id=user.client_id, ip=client_ip(request))
    # Always the same answer: never reveal whether an account exists.
    return _page(request, state="sent")


@router.get("/account/delete/confirm")
async def delete_confirm_page(
    request: Request, token: str = "", db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis)
):
    found = await peek_account_deletion_token(redis, token) if token else None
    user = await load_user(db, found[0]) if found else None
    if user is None or not token_matches_email(found[1], user.email):
        return _page(request, 400, state="invalid")
    return _page(request, state="confirm", token=token, email=user.email, apps=await _app_names(db, user))


@router.post("/account/delete/confirm")
async def delete_confirmed(
    request: Request,
    token: str = Form(""),
    confirm: str = Form(""),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    await bypass_tenant_rls(db)
    if confirm != "yes":
        found = await peek_account_deletion_token(redis, token)
        user = await load_user(db, found[0]) if found else None
        if user is None:
            return _page(request, 400, state="invalid")
        return _page(request, 400, state="confirm", token=token, email=user.email, apps=await _app_names(db, user),
                     error="Tick the box to confirm.")
    taken = await consume_account_deletion_token(redis, token)
    user = await load_user(db, taken[0]) if taken else None
    # The link proves control of the address it was sent to; if the account's
    # email has changed since, that address no longer speaks for it.
    if user is None or not token_matches_email(taken[1], user.email):
        return _page(request, 400, state="invalid")
    await release_held_link(redis, token)
    return await _delete(request, db, redis, user, "email_link")
