import re
import json
import logging
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.auth import get_current_admin
from app.admin.analytics import analytics, outcome
from app.admin.overview import attention, pulse
from app.audit import LIVE_CHANNEL, client_ip, log_event, record_failed_login, recent_events
from app.auth.password_policy import check_new_password
from app.oidc.clients import previous_secret_live
from app.oidc.redirect_uris import validated_redirect_uris
from app.auth.identity import email_taken, emails_clashing_on_join, normalize_email
from app.auth.teams import has_app_access
from app.oidc.backchannel import check_logout_uri
from app.oidc.cimd import is_cimd_client_id
from app.oidc.id_token import RESERVED_CLAIMS
from app.auth import mfa
from app.auth.lockout import (
    clear_login_failures,
    is_locked,
    login_locked,
    record_failure,
    record_login_failure,
)
from app.auth.password_reset import create_email_verification_token, create_password_reset_token, revoke_recovery_tokens
from app.auth.passwords import burn_password_check, hash_password_async, verify_password_async
from app.auth.sessions import (
    create_session,
    delete_session,
    get_session_user,
    revoke_all_sessions_for_user,
    revoke_other_sessions,
)
from app.config import get_settings
from app.db.models import (
    DEFAULT_CLIENT_SESSION_TTL_SECONDS,
    AdminUser,
    AuditEvent,
    Client,
    ClientAccessGrant,
    ClientRole,
    ClientRoleInclude,
    Contact,
    Consent,
    RefreshToken,
    Resource,
    Team,
    TeamAppAccess,
    TeamMember,
    TeamRole,
    User,
    UserPool,
    UserRoleAssignment,
    WebAuthnCredential,
)
from app.db.contacts import upsert_contact
from app.db.pools import get_or_create_pool
from app.db.redis_client import get_redis
from app.db.session import get_db
from app.db.tenant import bypass_tenant_rls
from app.email import (
    dismiss_held_link,
    held_links,
    is_smtp_configured,
    send_password_reset_email,
    send_verification_email,
)
from app.middleware.rate_limit import limiter
from app.oidc.embed import allowed_embed_origins, normalize_origin
from app.oidc.refresh import revoke_all_refresh_tokens_for_user

router = APIRouter(prefix="/admin/api")

ALL_GRANT_TYPES = ["authorization_code", "refresh_token", "client_credentials"]
MIN_CLIENT_SESSION_TTL_SECONDS = 5 * 60


async def require_admin(
    request: Request, db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis)
) -> AdminUser:
    admin = await get_current_admin(request, db, redis)
    if admin is None:
        raise HTTPException(401, "not_authenticated")
    return admin


def _admin_json(admin: AdminUser) -> dict:
    return {
        "id": str(admin.id),
        "email": admin.email,
        "must_change_password": admin.must_change_password,
        "mfa_enabled": bool(admin.mfa_secret),
    }


async def _admin_second_factor(db: AsyncSession, redis: Redis, admin: AdminUser, code: str) -> bool:
    if await mfa.check_code(redis, f"admin:{admin.id}", admin.mfa_secret, code):
        return True
    remaining = mfa.use_recovery_code(admin.mfa_recovery_codes, code)
    if remaining is None:
        return False
    admin.mfa_recovery_codes = remaining
    await db.commit()
    log_event("admin_mfa_recovery_code_used", admin_id=str(admin.id), remaining=len(remaining))
    return True


async def _client_with_pool(db: AsyncSession, client_id: str) -> tuple[Client, str]:
    """The client and its login group's name, in one query -- every handler
    that changes a client returns both."""
    row = (
        await db.execute(
            select(Client, UserPool.name)
            .outerjoin(UserPool, Client.user_pool_id == UserPool.id)
            .where(Client.client_id == client_id)
        )
    ).first()
    if row is None:
        raise HTTPException(404, "unknown_client")
    return row[0], row[1] or ""


def _client_json(client: Client, pool_name: str) -> dict:
    return {
        "id": str(client.id),
        "client_id": client.client_id,
        "client_name": client.client_name,
        "client_type": client.client_type,
        "registration_method": client.registration_method,
        "application_type": client.application_type,
        "redirect_uris": client.redirect_uris,
        "grant_types": client.grant_types,
        "allowed_scope": client.allowed_scope,
        "allow_signup": client.allow_signup,
        "enabled": client.enabled,
        "mtls_cert_thumbprint": client.mtls_cert_thumbprint,
        "logo_url": client.logo_url,
        "brand_color": client.brand_color,
        "restrict_access": client.restrict_access,
        "roles_enabled": client.roles_enabled,
        "allow_signup_role_selection": client.allow_signup_role_selection,
        "require_verified_email": client.require_verified_email,
        "require_mfa": client.require_mfa,
        # When the secret it replaced stops working; None once it has.
        "previous_secret_expires_at": (
            client.previous_secret_expires_at.isoformat() if previous_secret_live(client) else None
        ),
        "cimd_fetched_at": client.cimd_fetched_at.isoformat() if client.cimd_fetched_at else None,
        "session_ttl_seconds": client.session_ttl_seconds,
        # 0 = the deployment-wide lifetime, also given here for the console.
        "access_token_ttl_seconds": client.access_token_ttl_seconds,
        "refresh_token_ttl_seconds": client.refresh_token_ttl_seconds,
        "server_access_token_ttl_seconds": get_settings().access_token_ttl_seconds,
        "server_refresh_token_ttl_seconds": get_settings().refresh_token_ttl_seconds,
        "post_logout_redirect_uris": client.post_logout_redirect_uris or [],
        "embed_origins": client.embed_origins or [],
        # What actually may embed: its redirect URIs' sites plus embed_origins.
        "embed_allowed_origins": allowed_embed_origins(client),
        "roles_claim": client.roles_claim or "roles",
        "backchannel_logout_uri": client.backchannel_logout_uri,
        "signup_team_id": str(client.signup_team_id) if client.signup_team_id else None,
        "pool_name": pool_name or None,
    }


ROLES_CLAIM_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_:./\-]{0,99}$")


def _validated_roles_claim(name: str) -> str:
    name = name.strip() or "roles"
    if not ROLES_CLAIM_PATTERN.match(name) or name in RESERVED_CLAIMS:
        raise HTTPException(
            400, f"'{name}' can't be used as the roles claim: use letters, digits, _ : . / - and not a standard claim name"
        )
    return name


async def _validated_signup_team(db: AsyncSession, team_id: str) -> uuid.UUID | None:
    if not team_id:
        return None
    try:
        team = await db.get(Team, uuid.UUID(team_id))
    except ValueError:
        team = None
    if team is None:
        raise HTTPException(400, "That team no longer exists")
    return team.id


MIN_ACCESS_TOKEN_TTL_SECONDS = 60
MIN_REFRESH_TOKEN_TTL_SECONDS = 5 * 60


def _validated_token_ttl(seconds: int, kind: str, minimum: int, server_seconds: int) -> int:
    """An app's own token lifetime: 0 (the deployment-wide one) or shorter
    than it. Never longer -- see Client.access_token_ttl_seconds."""
    if seconds == 0:
        return 0
    if not minimum <= seconds <= server_seconds:
        raise HTTPException(
            400, f"The {kind} lifetime must be between {minimum} and {server_seconds} seconds (the server's own), or 0 for the server's"
        )
    return seconds


def _validated_session_ttl(seconds: int) -> int:
    if seconds == 0:  # no per-application limit
        return 0
    # The upper bound is the refresh-token lifetime: nothing keeps a sign-in
    # alive longer than that, so a larger value would be a promise the
    # service can't keep.
    maximum = get_settings().refresh_token_ttl_seconds
    if not MIN_CLIENT_SESSION_TTL_SECONDS <= seconds <= maximum:
        raise HTTPException(
            400,
            f"Sign-in timeout must be between {MIN_CLIENT_SESSION_TTL_SECONDS // 60} minutes "
            f"and {maximum // 86400} days",
        )
    return seconds


def _split_lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


def _redirect_uris(value: str) -> list[str]:
    """One redirect URI per line, checked -- see app/oidc/redirect_uris.py."""
    try:
        return validated_redirect_uris(_split_lines(value), allow_private_http=True)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _embed_origins(value: str) -> list[str]:
    """One origin per line, normalized -- see app/oidc/embed.py."""
    try:
        return [normalize_origin(line) for line in _split_lines(value)]
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


_GRANT_TYPES = ("authorization_code", "refresh_token", "client_credentials")


def _validated_grant_types(grant_types: list[str], client: Client) -> list[str]:
    """What an existing application may do, as changed from its Manage page."""
    if not grant_types or any(g not in _GRANT_TYPES for g in grant_types):
        raise HTTPException(400, "Choose at least one thing this application is allowed to do")
    if "refresh_token" in grant_types and "authorization_code" not in grant_types:
        raise HTTPException(400, "Keeping people signed in needs them to be able to log in")
    if "client_credentials" in grant_types and (
        client.client_type == "public" or client.registration_method in ("dcr", "cimd")
    ):
        # No secret to prove it's really this app -- see app/oidc/token.py.
        raise HTTPException(400, "Only an application that keeps a secret can talk to the server directly")
    return [g for g in _GRANT_TYPES if g in grant_types]


def _user_json(user: User, client_name: str | None, pool_name: str | None) -> dict:
    return {
        "id": str(user.id),
        "email": user.email,
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone": user.phone,
        "client_id": user.client_id,
        "client_name": client_name,
        "pool_name": pool_name or None,
        "status": user.status,
        "email_verified": user.email_verified,
        "mfa_enabled": bool(user.mfa_secret),
    }


def _pool_json(pool: UserPool) -> dict:
    return {"id": str(pool.id), "name": pool.name, "restrict_new_apps": pool.restrict_new_apps}


def _resource_json(resource: Resource) -> dict:
    return {
        "resource_id": resource.resource_id,
        "name": resource.name,
        "metadata_url": resource.metadata_url,
        "enabled": resource.enabled,
        "require_verified_email": resource.require_verified_email,
    }


async def _admin_emails(db: AsyncSession) -> dict[str, str]:
    """Admin id -> email, so the Activity log names who did something
    instead of showing an id. There are only ever a handful of admins."""
    rows = await db.execute(select(AdminUser.id, AdminUser.email))
    return {str(admin_id): email for admin_id, email in rows.all()}


def _format_events(raw_events: list[dict], admin_emails: dict[str, str] | None = None) -> list[dict]:
    events = []
    for raw in raw_events:
        ts, level, event = raw["ts"], raw["level"], raw["event"]
        extra = {k: v for k, v in raw.items() if k not in ("id", "ts", "level", "event")}
        if admin_emails and str(extra.get("admin_id")) in admin_emails:
            extra["admin"] = admin_emails[str(extra.pop("admin_id"))]
        events.append(
            {
                "id": raw.get("id"),
                "ts": ts,
                "outcome": outcome(event, level),
                "time": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "level": level,
                "event": event,
                "extra": extra,
            }
        )
    return events


# --- First-run setup ---
#
# No admin is seeded by default (see app/admin/seed.py) -- the first person
# to open /admin sees a setup screen instead of a login screen, and this is
# what backs it. Once one admin exists, /setup permanently refuses to create
# another; use POST /users (there is no such general admin-creation endpoint
# by design) or a direct DB insert for additional admins.


@router.get("/setup-status")
async def api_setup_status(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(func.count()).select_from(AdminUser))
    return {"needs_setup": result.scalar_one() == 0}


class SetupBody(BaseModel):
    email: str
    password: str
    confirm_password: str


@router.post("/setup")
async def api_setup(
    request: Request,
    body: SetupBody,
    response: Response,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    existing = await db.execute(select(func.count()).select_from(AdminUser))
    if existing.scalar_one() > 0:
        raise HTTPException(409, "Setup has already been completed")

    if body.password != body.confirm_password:
        raise HTTPException(400, "Passwords do not match")
    if problem := await check_new_password(body.password, email=body.email):
        raise HTTPException(400, problem)

    admin = AdminUser(email=body.email, password_hash=await hash_password_async(body.password), must_change_password=False)
    db.add(admin)
    await db.commit()
    log_event("admin_setup_completed", admin_id=str(admin.id), email=admin.email)

    settings = get_settings()
    session_id = await create_session(
        redis, str(admin.id), ip=client_ip(request), user_agent=request.headers.get("user-agent"),
        ttl=settings.admin_session_ttl_seconds,
    )
    response.set_cookie(
        settings.admin_session_cookie_name,
        session_id,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        max_age=settings.admin_session_ttl_seconds,
    )
    return _admin_json(admin)


# --- Auth ---


class LoginBody(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)
    # Only when two-step sign-in is on: an authenticator or recovery code.
    code: str = Field("", max_length=64)


@router.post("/login")
@limiter.limit(get_settings().rate_limit_admin_login)
async def api_login(
    request: Request,
    body: LoginBody,
    response: Response,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    settings = get_settings()
    ip = client_ip(request)
    # Counted per email *and* address, like the people's login form: a
    # stranger typing the admin's email wrong must not lock the admin out.
    if await login_locked(redis, body.email, ip, scope="admin"):
        log_event("admin_login_failure", level=logging.WARNING, email=body.email, ip=ip, reason="locked_out")
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")

    result = await db.execute(select(AdminUser).where(AdminUser.email == body.email))
    admin = result.scalar_one_or_none()

    if admin is None:
        # Same work as a real check, so timing doesn't reveal admin emails.
        await burn_password_check(body.password)
    if admin is None or not await verify_password_async(body.password, admin.password_hash):
        await record_login_failure(redis, body.email, ip, scope="admin")
        log_event("admin_login_failure", level=logging.WARNING, email=body.email, ip=ip)
        if await record_failed_login(redis, f"admin:{body.email}"):
            log_event(
                "anomalous_activity", level=logging.WARNING, reason="repeated_admin_login_failures",
                email=body.email, ip=ip,
            )
        raise HTTPException(401, "Invalid email or password")

    if admin.mfa_secret:
        if not body.code.strip():
            raise HTTPException(401, "mfa_required")
        if not await _admin_second_factor(db, redis, admin, body.code):
            await record_login_failure(redis, body.email, ip, scope="admin")
            log_event("admin_login_failure", level=logging.WARNING, email=body.email, ip=client_ip(request), reason="invalid_mfa_code")
            raise HTTPException(401, "That code didn't match")

    await clear_login_failures(redis, body.email, ip, scope="admin")
    log_event("admin_login_success", admin_id=str(admin.id), ip=client_ip(request))
    session_id = await create_session(
        redis, str(admin.id), ip=client_ip(request), user_agent=request.headers.get("user-agent"),
        ttl=settings.admin_session_ttl_seconds,
    )
    response.set_cookie(
        settings.admin_session_cookie_name,
        session_id,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        max_age=settings.admin_session_ttl_seconds,
    )
    return _admin_json(admin)


@router.post("/logout", status_code=204)
async def api_logout(request: Request, response: Response, redis: Redis = Depends(get_redis)):
    settings = get_settings()
    session_id = request.cookies.get(settings.admin_session_cookie_name)
    if session_id:
        await delete_session(redis, session_id)
    response.delete_cookie(settings.admin_session_cookie_name)


@router.get("/me")
async def api_me(admin: AdminUser = Depends(require_admin)):
    return _admin_json(admin)


# --- Dashboard ---


@router.get("/dashboard")
async def api_dashboard(
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """Everything the Dashboard shows, in one request."""
    models = {"pools": UserPool, "clients": Client, "resources": Resource, "users": User}
    row = (
        await db.execute(select(*(select(func.count()).select_from(m).scalar_subquery() for m in models.values())))
    ).one()
    counts = dict(zip(models, row))

    week = await analytics(db, 7, top=0)
    return {
        "counts": counts,
        "recent": _format_events(await recent_events(db, 8), await _admin_emails(db)),
        "week": {"totals": week["totals"], "series": week["series"]},
        "pulse": await pulse(db),
        "attention": await attention(db, admin),
        "email_links": {"smtp_configured": is_smtp_configured(), "links": await held_links(redis)},
    }


# --- Login groups (pools) ---


@router.get("/pools")
async def api_list_pools(admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(UserPool).order_by(UserPool.name))
    # How many people each group has, in one query.
    counts = dict(
        (
            await db.execute(
                select(Client.user_pool_id, func.count(User.id))
                .join(User, User.client_id == Client.client_id)
                .where(Client.user_pool_id.is_not(None))
                .group_by(Client.user_pool_id)
            )
        ).all()
    )
    return [{**_pool_json(p), "user_count": counts.get(p.id, 0)} for p in result.scalars().all()]


class CreatePoolBody(BaseModel):
    name: str


@router.post("/pools", status_code=201)
async def api_create_pool(
    body: CreatePoolBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    pool = await get_or_create_pool(db, body.name)
    log_event("pool_created", pool_name=pool.name, admin_id=str(admin.id))
    return _pool_json(pool)


@router.delete("/pools/{name}", status_code=204)
async def api_delete_pool(
    name: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    result = await db.execute(select(UserPool).where(UserPool.name == name))
    pool = result.scalar_one_or_none()
    if pool is None:
        raise HTTPException(404)
    # Detach all clients from this pool (make them standalone) rather than
    # deleting them -- the pool is just a grouping, not a container.
    detached = (await db.execute(select(Client).where(Client.user_pool_id == pool.id))).scalars().all()
    for client in detached:
        client.user_pool_id = None
    await db.delete(pool)
    await db.commit()
    log_event("pool_deleted", pool_name=name, admin_id=str(admin.id))
    from app.auth.enforce import enforce_app

    for client in detached:
        await enforce_app(db, redis, client.client_id)


@router.post("/pools/{name}/assign-client", status_code=200)
async def api_pool_assign_client(
    name: str,
    body: dict,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Assign an application to this login group (sets client.user_pool_id)."""
    pool = (await db.execute(select(UserPool).where(UserPool.name == name))).scalar_one_or_none()
    if pool is None:
        raise HTTPException(404, "unknown_pool")
    client_id = body.get("client_id", "").strip()
    if not client_id:
        raise HTTPException(400, "client_id required")
    client = (await db.execute(select(Client).where(Client.client_id == client_id))).scalar_one_or_none()
    if client is None:
        raise HTTPException(404, "unknown_client")
    if client.user_pool_id != pool.id:
        clashes = await emails_clashing_on_join(db, client, pool.id)
        if clashes:
            shown = ", ".join(clashes[:5]) + (f" and {len(clashes) - 5} more" if len(clashes) > 5 else "")
            raise HTTPException(
                409,
                f"{len(clashes)} {'person has' if len(clashes) == 1 else 'people have'} an account in both "
                f"'{client.client_id}' and this login group ({shown}). Remove or rename one of each pair first, "
                "so each person has a single account in the group.",
            )
    client.user_pool_id = pool.id
    await db.commit()
    log_event("client_assigned_to_pool", client_id=client_id, pool_name=name, admin_id=str(admin.id))
    return {"ok": True}


@router.post("/pools/{name}/remove-client", status_code=200)
async def api_pool_remove_client(
    name: str,
    body: dict,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """Remove an application from this login group (makes it standalone)."""
    pool = (await db.execute(select(UserPool).where(UserPool.name == name))).scalar_one_or_none()
    if pool is None:
        raise HTTPException(404, "unknown_pool")
    client_id = body.get("client_id", "").strip()
    client = (await db.execute(select(Client).where(Client.client_id == client_id))).scalar_one_or_none()
    if client is None:
        raise HTTPException(404, "unknown_client")
    client.user_pool_id = None
    await db.commit()
    log_event("client_removed_from_pool", client_id=client_id, pool_name=name, admin_id=str(admin.id))
    # People from the group's other apps can't use it any more: signed out now.
    from app.auth.enforce import enforce_app

    await enforce_app(db, redis, client_id)
    return {"ok": True}


# --- Maintenance ---


@router.post("/maintenance/cleanup-empty-pools", status_code=200)
async def api_cleanup_empty_pools(
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Remove all pools that have no applications. Clients are detached (made standalone).
    Safe to call multiple times — idempotent.
    """
    empty_pools = (
        await db.execute(
            select(UserPool).where(
                ~UserPool.id.in_(
                    select(Client.user_pool_id).where(Client.user_pool_id.is_not(None)).scalar_subquery()
                )
            )
        )
    ).scalars().all()

    removed = []
    for pool in empty_pools:
        await db.delete(pool)
        removed.append(pool.name)

    await db.commit()
    log_event("cleanup_empty_pools", removed=removed, admin_id=str(admin.id))
    return {"removed_pools": removed}


# --- Contacts ---


@router.get("/contacts")
async def api_list_contacts(admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Contact).order_by(Contact.first_seen_at.desc()))
    contacts = result.scalars().all()
    return [
        {
            "id": str(c.id),
            "email": c.email,
            "first_seen_at": c.first_seen_at.isoformat(),
            "first_pool": c.first_pool,
            "first_app": c.first_app,
        }
        for c in contacts
    ]


# --- Resources ---


@router.get("/resources")
async def api_list_resources(admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Resource).order_by(Resource.name))
    # Access tokens issued for each resource over the last 30 days, from the
    # Activity log, in one query.
    resource_col = AuditEvent.data["resource"].as_string()
    issued = dict(
        (
            await db.execute(
                select(resource_col, func.count())
                .where(AuditEvent.event == "token_issued", AuditEvent.ts >= time.time() - 30 * 86400)
                .group_by(resource_col)
            )
        ).all()
    )
    return [{**_resource_json(r), "tokens_30d": issued.get(r.resource_id, 0)} for r in result.scalars().all()]


class CreateResourceBody(BaseModel):
    resource_id: str
    name: str
    metadata_url: str = ""
    # On for servers registered from the console.
    require_verified_email: bool = True


@router.post("/resources", status_code=201)
async def api_create_resource(
    body: CreateResourceBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    existing = await db.execute(select(Resource).where(Resource.resource_id == body.resource_id))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(400, f"'{body.resource_id}' already exists")

    resource = Resource(
        resource_id=body.resource_id,
        name=body.name,
        metadata_url=body.metadata_url or None,
        require_verified_email=body.require_verified_email,
    )
    db.add(resource)
    await db.commit()
    log_event("resource_created", resource_id=body.resource_id, admin_id=str(admin.id))
    return _resource_json(resource)


class EditResourceBody(BaseModel):
    name: str = ""
    metadata_url: str = ""
    # None = leave unchanged.
    require_verified_email: bool | None = None


@router.patch("/resources/{resource_id:path}")
async def api_edit_resource(
    resource_id: str,
    body: EditResourceBody,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Resource).where(Resource.resource_id == resource_id))
    resource = result.scalar_one_or_none()
    if resource is None:
        raise HTTPException(404, "unknown_resource")
    if body.name.strip():
        resource.name = body.name.strip()
    resource.metadata_url = body.metadata_url.strip() or None
    if body.require_verified_email is not None and body.require_verified_email != resource.require_verified_email:
        resource.require_verified_email = body.require_verified_email
        log_event(
            "resource_verified_email_" + ("required" if resource.require_verified_email else "optional"),
            resource_id=resource_id,
            admin_id=str(admin.id),
        )
    await db.commit()
    log_event("resource_updated", resource_id=resource_id, admin_id=str(admin.id))
    return _resource_json(resource)


@router.post("/resources/{resource_id:path}/toggle-enabled")
async def api_toggle_resource_enabled(
    resource_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Resource).where(Resource.resource_id == resource_id))
    resource = result.scalar_one_or_none()
    if resource is None:
        raise HTTPException(404, "unknown_resource")
    resource.enabled = not resource.enabled
    await db.commit()
    log_event(
        "resource_" + ("enabled" if resource.enabled else "disabled"),
        resource_id=resource_id,
        admin_id=str(admin.id),
    )
    return _resource_json(resource)


@router.post("/resources/{resource_id:path}/toggle-require-verified-email")
async def api_toggle_resource_require_verified_email(
    resource_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    resource = (await db.execute(select(Resource).where(Resource.resource_id == resource_id))).scalar_one_or_none()
    if resource is None:
        raise HTTPException(404, "unknown_resource")
    resource.require_verified_email = not resource.require_verified_email
    await db.commit()
    log_event(
        "resource_verified_email_" + ("required" if resource.require_verified_email else "optional"),
        resource_id=resource_id,
        admin_id=str(admin.id),
    )
    return _resource_json(resource)


@router.delete("/resources/{resource_id:path}", status_code=204)
async def api_delete_resource(
    resource_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Resource).where(Resource.resource_id == resource_id))
    resource = result.scalar_one_or_none()
    if resource is None:
        raise HTTPException(404, "unknown_resource")
    await db.delete(resource)
    await db.commit()
    log_event("resource_deleted", resource_id=resource_id, admin_id=str(admin.id))


@router.get("/system/endpoints")
async def api_system_endpoints(admin: AdminUser = Depends(require_admin)):
    settings = get_settings()
    issuer = settings.issuer.rstrip("/")
    return {
        "issuer": settings.issuer_url,
        "authorization_endpoint": f"{issuer}/authorize",
        "token_endpoint": f"{issuer}/token",
        "registration_endpoint": f"{issuer}/register",
        "userinfo_endpoint": f"{issuer}/userinfo",
        "revocation_endpoint": f"{issuer}/revoke",
        "end_session_endpoint": f"{issuer}/logout",
        "jwks_uri": f"{issuer}/jwks.json",
        "prm_endpoint": f"{issuer}/.well-known/oauth-protected-resource",
        "openid_configuration": f"{issuer}/.well-known/openid-configuration",
        "oauth_authorization_server": f"{issuer}/.well-known/oauth-authorization-server",
        "auth_widget_js": f"{issuer}/static/js/auth-widget.js",
        "auth_elements_js": f"{issuer}/static/js/auth-elements.js",
    }


# --- Clients (applications) ---


@router.get("/clients")
async def api_list_clients(admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Client, UserPool.name)
        .outerjoin(UserPool, Client.user_pool_id == UserPool.id)
        .order_by(Client.client_id)
    )
    return [_client_json(c, pool_name or "") for c, pool_name in result.all()]


class CreateClientBody(BaseModel):
    client_id: str
    client_name: str = ""
    client_type: Literal["public", "confidential"]
    redirect_uris: str = ""
    grant_types: list[str] = []
    scope: str = ""
    application_type: str = "web"
    user_pool: str = ""
    allow_signup: bool = False
    # On for apps added from the console; turn off for one that shouldn't wait.
    require_verified_email: bool = True
    logo_url: str = ""
    brand_color: str = ""
    # Omitted: websites get the 7-day default, everything else (mobile/AI
    # assistant/service clients) gets no per-application limit.
    session_ttl_seconds: int | None = None
    post_logout_redirect_uris: str = ""
    embed_origins: str = ""


@router.post("/clients", status_code=201)
async def api_create_client(
    body: CreateClientBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    if is_cimd_client_id(body.client_id.strip()):
        # https:// ids are how CIMD clients identify themselves; a client
        # made here with one would be confused with them.
        raise HTTPException(400, "An application ID can't be a web address (those are reserved for self-describing clients)")
    existing = await db.execute(select(Client).where(Client.client_id == body.client_id))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(400, f"client '{body.client_id}' already exists")
    if body.session_ttl_seconds is None:
        session_ttl = DEFAULT_CLIENT_SESSION_TTL_SECONDS if body.application_type == "web" else 0
    else:
        session_ttl = _validated_session_ttl(body.session_ttl_seconds)

    is_public = body.client_type == "public"
    client_secret = None if is_public else secrets.token_urlsafe(32)
    pool = await get_or_create_pool(db, body.user_pool.strip()) if body.user_pool.strip() else None

    client = Client(
        user_pool_id=pool.id if pool else None,
        client_id=body.client_id,
        client_name=body.client_name.strip() or None,
        client_secret_hash=await hash_password_async(client_secret) if client_secret else None,
        client_type=body.client_type,
        redirect_uris=_redirect_uris(body.redirect_uris),
        grant_types=[],
        allowed_scope=body.scope,
        registration_method="static",
        application_type=body.application_type,
        allow_signup=body.allow_signup,
        require_verified_email=body.require_verified_email,
        logo_url=body.logo_url.strip() or None,
        brand_color=body.brand_color.strip() or None,
        session_ttl_seconds=session_ttl,
        post_logout_redirect_uris=_redirect_uris(body.post_logout_redirect_uris),
        embed_origins=_embed_origins(body.embed_origins),
        # The group says nobody gets into its new apps until chosen.
        restrict_access=bool(pool and pool.restrict_new_apps),
    )
    # The same rules as editing it later -- e.g. no client_credentials
    # without a secret.
    client.grant_types = _validated_grant_types(body.grant_types or ["authorization_code", "refresh_token"], client)
    db.add(client)
    await db.commit()

    log_event("client_created", client_id=client.client_id, admin_id=str(admin.id))
    result = {**_client_json(client, pool.name if pool else ""), "client_secret": client_secret}
    return result


class EditClientBody(BaseModel):
    client_name: str = ""
    redirect_uris: str = ""
    scope: str = ""
    # None = leave unchanged, so older callers that only send the three
    # fields above don't reset these.
    session_ttl_seconds: int | None = None
    post_logout_redirect_uris: str | None = None
    embed_origins: str | None = None
    grant_types: list[str] | None = None
    # Also settable here so the Manage page saves in one request; the
    # /branding and /mtls endpoints stay for existing callers.
    logo_url: str | None = None
    brand_color: str | None = None
    mtls_thumbprint: str | None = None
    roles_claim: str | None = None
    backchannel_logout_uri: str | None = None
    signup_team_id: str | None = None  # "" = no team
    access_token_ttl_seconds: int | None = None  # 0 = the server's
    refresh_token_ttl_seconds: int | None = None


@router.patch("/clients/{client_id}")
async def api_edit_client(
    client_id: str, body: EditClientBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    client, pool_name = await _client_with_pool(db, client_id)
    client.client_name = body.client_name.strip() or None
    client.redirect_uris = _redirect_uris(body.redirect_uris)
    client.allowed_scope = body.scope
    if body.session_ttl_seconds is not None:
        client.session_ttl_seconds = _validated_session_ttl(body.session_ttl_seconds)
    if body.post_logout_redirect_uris is not None:
        client.post_logout_redirect_uris = _redirect_uris(body.post_logout_redirect_uris)
    if body.embed_origins is not None:
        client.embed_origins = _embed_origins(body.embed_origins)
    if body.grant_types is not None:
        client.grant_types = _validated_grant_types(body.grant_types, client)
    if body.logo_url is not None:
        client.logo_url = body.logo_url.strip() or None
    if body.brand_color is not None:
        client.brand_color = body.brand_color.strip() or None
    if body.mtls_thumbprint is not None:
        client.mtls_cert_thumbprint = body.mtls_thumbprint.strip().upper() or None
    if body.roles_claim is not None:
        client.roles_claim = _validated_roles_claim(body.roles_claim)
    if body.backchannel_logout_uri is not None:
        client.backchannel_logout_uri = check_logout_uri(body.backchannel_logout_uri)
    if body.signup_team_id is not None:
        client.signup_team_id = await _validated_signup_team(db, body.signup_team_id)
    settings = get_settings()
    if body.access_token_ttl_seconds is not None:
        client.access_token_ttl_seconds = _validated_token_ttl(
            body.access_token_ttl_seconds, "access token", MIN_ACCESS_TOKEN_TTL_SECONDS, settings.access_token_ttl_seconds
        )
    if body.refresh_token_ttl_seconds is not None:
        client.refresh_token_ttl_seconds = _validated_token_ttl(
            body.refresh_token_ttl_seconds, "refresh token", MIN_REFRESH_TOKEN_TTL_SECONDS, settings.refresh_token_ttl_seconds
        )
    await db.commit()
    return _client_json(client, pool_name)


@router.delete("/clients/{client_id}", status_code=204)
async def api_delete_client(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db), redis: Redis = Depends(get_redis)
):
    result = await db.execute(select(Client).where(Client.client_id == client_id))
    client = result.scalar_one_or_none()
    if client is None:
        raise HTTPException(404, "unknown_client")

    # End every sign-in to this app first, in Redis as well as Postgres
    # (and cut off its access tokens): a Redis copy left behind would come
    # back to life if an app with the same client_id were created later.
    signed_in = (
        await db.execute(
            select(RefreshToken.user_id).where(RefreshToken.client_id == client_id, RefreshToken.revoked_at.is_(None)).distinct()
        )
    ).scalars().all()
    for uid in signed_in:
        await revoke_all_refresh_tokens_for_user(db, redis, str(uid), client_id, notify_apps=False)

    # A real DELETE, not a soft one -- clear every row that points at this
    # client_id first, since none of those foreign keys cascade at the DB
    # level. Order matters: user_role_assignments references client_roles,
    # so it has to go before client_roles does.
    for model in (UserRoleAssignment, TeamRole, ClientRoleInclude, ClientRole, ClientAccessGrant, TeamAppAccess, Consent, RefreshToken):
        await db.execute(delete(model).where(model.client_id == client_id))

    # Delete all users who registered through this client.
    for u in (await db.execute(select(User).where(User.client_id == client_id))).scalars().all():
        await _hard_delete_user(db, redis, u)

    pool_id = client.user_pool_id
    await db.delete(client)
    await db.flush()

    # If this was the last application in the pool, delete the empty pool.
    if pool_id is not None:
        remaining = await db.scalar(
            select(func.count()).select_from(Client).where(Client.user_pool_id == pool_id)
        )
        if not remaining:
            pool = await db.get(UserPool, pool_id)
            if pool:
                await db.delete(pool)

    await db.commit()
    log_event("client_deleted", client_id=client_id, admin_id=str(admin.id))


class MtlsBody(BaseModel):
    thumbprint: str = ""


@router.post("/clients/{client_id}/mtls")
async def api_set_client_mtls(
    client_id: str, body: MtlsBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    client, pool_name = await _client_with_pool(db, client_id)
    client.mtls_cert_thumbprint = body.thumbprint.strip().upper() or None
    await db.commit()
    return _client_json(client, pool_name)


# Long enough to roll a new secret out to every service, short enough that
# a leaked one doesn't linger.
MAX_SECRET_OVERLAP_HOURS = 7 * 24


class RotateSecretBody(BaseModel):
    # 0: the old secret stops working straight away (it leaked).
    keep_old_hours: int = 24


@router.post("/clients/{client_id}/rotate-secret")
async def api_rotate_client_secret(
    client_id: str, body: RotateSecretBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """A new secret, shown once. The old one keeps working for
    `keep_old_hours` so services can switch over; any older one ends now."""
    client, pool_name = await _client_with_pool(db, client_id)
    if client.client_type != "confidential" or client.registration_method != "static":
        raise HTTPException(400, "Only an application you added here, that keeps a secret, has one to replace")
    if not 0 <= body.keep_old_hours <= MAX_SECRET_OVERLAP_HOURS:
        raise HTTPException(400, f"Keep the old secret for 0 to {MAX_SECRET_OVERLAP_HOURS} hours")
    new_secret = secrets.token_urlsafe(32)
    if body.keep_old_hours and client.client_secret_hash:
        client.previous_secret_hash = client.client_secret_hash
        client.previous_secret_expires_at = datetime.now(timezone.utc) + timedelta(hours=body.keep_old_hours)
    else:
        client.previous_secret_hash = client.previous_secret_expires_at = None
    client.client_secret_hash = await hash_password_async(new_secret)
    await db.commit()
    log_event("client_secret_rotated", client_id=client_id, admin_id=str(admin.id), keep_old_hours=body.keep_old_hours)
    return {**_client_json(client, pool_name), "client_secret": new_secret}


@router.post("/clients/{client_id}/end-previous-secret")
async def api_end_previous_client_secret(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """Every service has the new secret: stop accepting the old one now."""
    client, pool_name = await _client_with_pool(db, client_id)
    client.previous_secret_hash = client.previous_secret_expires_at = None
    await db.commit()
    log_event("client_previous_secret_ended", client_id=client_id, admin_id=str(admin.id))
    return _client_json(client, pool_name)


class BrandingBody(BaseModel):
    logo_url: str = ""
    brand_color: str = ""


@router.post("/clients/{client_id}/branding")
async def api_set_client_branding(
    client_id: str, body: BrandingBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """Applied to this client's login/signup/consent pages -- see
    app/oidc/authorize.py's _branding() and app/templates/base.html.
    """
    client, pool_name = await _client_with_pool(db, client_id)
    client.logo_url = body.logo_url.strip() or None
    client.brand_color = body.brand_color.strip() or None
    await db.commit()
    return _client_json(client, pool_name)


@router.post("/clients/{client_id}/toggle-signup")
async def api_toggle_client_signup(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    client, pool_name = await _client_with_pool(db, client_id)
    client.allow_signup = not client.allow_signup
    await db.commit()
    return _client_json(client, pool_name)


@router.post("/clients/{client_id}/toggle-enabled")
async def api_toggle_client_enabled(
    client_id: str,
    request: Request,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    client, pool_name = await _client_with_pool(db, client_id)
    client.enabled = not client.enabled
    await db.commit()
    log_event(
        "client_" + ("enabled" if client.enabled else "disabled"), client_id=client_id, admin_id=str(admin.id)
    )
    return _client_json(client, pool_name)


@router.post("/clients/{client_id}/toggle-restrict-access")
async def api_toggle_client_restrict_access(
    client_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    client, pool_name = await _client_with_pool(db, client_id)
    client.restrict_access = not client.restrict_access
    await db.commit()
    log_event(
        "client_restrict_access_" + ("enabled" if client.restrict_access else "disabled"),
        client_id=client_id,
        admin_id=str(admin.id),
    )
    if client.restrict_access:
        # Anyone signed in who isn't on the list is signed out of it now.
        from app.auth.enforce import enforce_app

        await enforce_app(db, redis, client_id)
        client, pool_name = await _client_with_pool(db, client_id)
    return _client_json(client, pool_name)


@router.get("/clients/{client_id}/access")
async def api_list_client_access(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(User.id, User.email, ClientAccessGrant.expires_at)
        .join(ClientAccessGrant, ClientAccessGrant.user_id == User.id)
        .where(ClientAccessGrant.client_id == client_id)
        .order_by(User.email)
    )
    return [
        {"user_id": str(user_id), "email": email, "expires_at": expires.isoformat() if expires else None}
        for user_id, email, expires in result.all()
    ]


class ClientAccessBody(BaseModel):
    user_id: str
    # Access ends by itself then (e.g. a contractor); None = no end.
    expires_at: datetime | None = None


@router.post("/clients/{client_id}/access", status_code=201)
async def api_grant_client_access(
    client_id: str, body: ClientAccessBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    client = (await db.execute(select(Client).where(Client.client_id == client_id))).scalar_one_or_none()
    if client is None:
        raise HTTPException(404, "unknown_client")
    user = await db.get(User, uuid.UUID(body.user_id))
    if user is None:
        raise HTTPException(400, "unknown_user")
    user_client = (await db.execute(select(Client).where(Client.client_id == user.client_id))).scalar_one_or_none()
    in_same_pool = (
        client.user_pool_id is not None
        and user_client is not None
        and user_client.user_pool_id == client.user_pool_id
    )
    if user.client_id != client.client_id and not in_same_pool:
        raise HTTPException(400, "That user isn't in this app's login group")

    existing = await db.execute(
        select(ClientAccessGrant).where(
            ClientAccessGrant.client_id == client_id, ClientAccessGrant.user_id == user.id
        )
    )
    expires = _future(body.expires_at)
    grant = existing.scalar_one_or_none()
    if grant is None:
        db.add(ClientAccessGrant(client_id=client_id, user_id=user.id, expires_at=expires))
    elif grant.expires_at != expires:
        grant.expires_at = expires
    await db.commit()
    log_event(
        "client_access_granted",
        client_id=client_id,
        user_id=str(user.id),
        expires_at=expires.isoformat() if expires else None,
        admin_id=str(admin.id),
    )
    return {"user_id": str(user.id), "email": user.email}


@router.delete("/clients/{client_id}/access/{user_id}", status_code=204)
async def api_revoke_client_access(
    client_id: str,
    user_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    result = await db.execute(
        select(ClientAccessGrant).where(
            ClientAccessGrant.client_id == client_id, ClientAccessGrant.user_id == uuid.UUID(user_id)
        )
    )
    grant = result.scalar_one_or_none()
    if grant is None:
        raise HTTPException(404, "not_granted")
    await db.delete(grant)
    await db.commit()
    # Their signed-in app stops renewing right away, not after 30 days --
    # unless a team still gives them access.
    if not await has_app_access(db, client_id, user_id):
        await revoke_all_refresh_tokens_for_user(db, redis, user_id, client_id)
    log_event("client_access_revoked", client_id=client_id, user_id=user_id, admin_id=str(admin.id))


# --- Roles ---
# This service only stores and reports role assignments (see the "roles"
# claim added to /userinfo in app/oidc/userinfo.py) -- it never decides
# what a role is allowed to do. That's entirely up to the application.


@router.post("/clients/{client_id}/toggle-roles-enabled")
async def api_toggle_client_roles_enabled(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    client, pool_name = await _client_with_pool(db, client_id)
    client.roles_enabled = not client.roles_enabled
    await db.commit()
    return _client_json(client, pool_name)


@router.post("/clients/{client_id}/toggle-signup-role-selection")
async def api_toggle_signup_role_selection(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    client, pool_name = await _client_with_pool(db, client_id)
    client.allow_signup_role_selection = not client.allow_signup_role_selection
    await db.commit()
    return _client_json(client, pool_name)


@router.post("/clients/{client_id}/toggle-require-verified-email")
async def api_toggle_require_verified_email(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    client, pool_name = await _client_with_pool(db, client_id)
    client.require_verified_email = not client.require_verified_email
    await db.commit()
    log_event(
        "client_verified_email_" + ("required" if client.require_verified_email else "optional"),
        client_id=client_id,
        admin_id=str(admin.id),
    )
    return _client_json(client, pool_name)


@router.post("/clients/{client_id}/toggle-require-mfa")
async def api_toggle_require_mfa(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """Takes effect at each person's next sign-in to the app; refresh tokens
    it already handed out keep working until they end."""
    client, pool_name = await _client_with_pool(db, client_id)
    client.require_mfa = not client.require_mfa
    await db.commit()
    log_event(
        "client_mfa_" + ("required" if client.require_mfa else "optional"),
        client_id=client_id,
        admin_id=str(admin.id),
    )
    return _client_json(client, pool_name)


@router.get("/clients/{client_id}/unverified-users")
async def api_count_unverified_users(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """How many people who can log in to this app haven't verified their
    email -- the ones asked to verify if the app starts requiring it."""
    client, _ = await _client_with_pool(db, client_id)
    accounts = select(func.count()).select_from(User).where(User.email_verified.is_(False), User.status == "active")
    if client.user_pool_id is not None:
        accounts = accounts.where(
            User.client_id.in_(select(Client.client_id).where(Client.user_pool_id == client.user_pool_id))
        )
    else:
        accounts = accounts.where(User.client_id == client.client_id)
    return {"count": await db.scalar(accounts) or 0}


@router.get("/clients/{client_id}/roles")
async def api_list_client_roles(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(ClientRole.name).where(ClientRole.client_id == client_id).order_by(ClientRole.name)
    )
    return [name for (name,) in result.all()]


class CreateRoleBody(BaseModel):
    name: str


@router.post("/clients/{client_id}/roles", status_code=201)
async def api_create_client_role(
    client_id: str, body: CreateRoleBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    client = (await db.execute(select(Client).where(Client.client_id == client_id))).scalar_one_or_none()
    if client is None:
        raise HTTPException(404, "unknown_client")
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Role name can't be empty")

    existing = await db.execute(
        select(ClientRole).where(ClientRole.client_id == client_id, ClientRole.name == name)
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(400, f"Role '{name}' already exists for this app")

    db.add(ClientRole(client_id=client_id, name=name))
    await db.commit()
    return {"name": name}


@router.delete("/clients/{client_id}/roles/{name}", status_code=204)
async def api_delete_client_role(
    client_id: str, name: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(ClientRole).where(ClientRole.client_id == client_id, ClientRole.name == name)
    )
    role = result.scalar_one_or_none()
    if role is None:
        raise HTTPException(404, "unknown_role")

    assignments = await db.execute(
        select(UserRoleAssignment).where(
            UserRoleAssignment.client_id == client_id, UserRoleAssignment.role == name
        )
    )
    for assignment in assignments.scalars().all():
        await db.delete(assignment)
    await db.execute(delete(TeamRole).where(TeamRole.client_id == client_id, TeamRole.role == name))
    await db.execute(
        delete(ClientRoleInclude).where(
            ClientRoleInclude.client_id == client_id,
            (ClientRoleInclude.role == name) | (ClientRoleInclude.includes == name),
        )
    )
    await db.delete(role)
    await db.commit()
    log_event("client_role_deleted", client_id=client_id, role=name, admin_id=str(admin.id))


@router.get("/clients/{client_id}/user-roles")
async def api_list_client_user_roles(
    client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """Every user in this client's login group, with the role names (from
    this client's own roles) each currently holds -- the data behind the
    admin's role-assignment grid.
    """
    client = (await db.execute(select(Client).where(Client.client_id == client_id))).scalar_one_or_none()
    if client is None:
        raise HTTPException(404, "unknown_client")

    if client.user_pool_id is not None:
        pool_client_ids = select(Client.client_id).where(Client.user_pool_id == client.user_pool_id)
        users = await db.execute(
            select(User).where(User.client_id.in_(pool_client_ids)).order_by(User.email)
        )
    else:
        users = await db.execute(
            select(User).where(User.client_id == client.client_id).order_by(User.email)
        )
    assignments = await db.execute(
        select(UserRoleAssignment.user_id, UserRoleAssignment.role).where(
            UserRoleAssignment.client_id == client_id
        )
    )
    roles_by_user: dict[uuid.UUID, list[str]] = {}
    for user_id, role in assignments.all():
        roles_by_user.setdefault(user_id, []).append(role)

    return [
        {"user_id": str(u.id), "email": u.email, "roles": roles_by_user.get(u.id, [])}
        for u in users.scalars().all()
    ]


class AssignRoleBody(BaseModel):
    client_id: str
    role: str


@router.post("/users/{user_id}/roles", status_code=201)
async def api_assign_user_role(
    user_id: str, body: AssignRoleBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    user = await db.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(404, "unknown_user")
    role = (
        await db.execute(
            select(ClientRole).where(ClientRole.client_id == body.client_id, ClientRole.name == body.role)
        )
    ).scalar_one_or_none()
    if role is None:
        raise HTTPException(404, "unknown_role")

    role_client = (
        await db.execute(select(Client).where(Client.client_id == body.client_id))
    ).scalar_one_or_none()
    if role_client is None:
        raise HTTPException(400, "That role belongs to an unknown app")
    user_client = (await db.execute(select(Client).where(Client.client_id == user.client_id))).scalar_one_or_none()
    in_same_pool = (
        role_client.user_pool_id is not None
        and user_client is not None
        and user_client.user_pool_id == role_client.user_pool_id
    )
    if user.client_id != role_client.client_id and not in_same_pool:
        raise HTTPException(400, "That role belongs to an app outside this user's login group")

    existing = await db.execute(
        select(UserRoleAssignment).where(
            UserRoleAssignment.user_id == user.id,
            UserRoleAssignment.client_id == body.client_id,
            UserRoleAssignment.role == body.role,
        )
    )
    if existing.scalar_one_or_none() is None:
        db.add(UserRoleAssignment(user_id=user.id, client_id=body.client_id, role=body.role))
        await db.commit()
        log_event("user_role_assigned", user_id=user_id, client_id=body.client_id, role=body.role, admin_id=str(admin.id))
    return {"user_id": user_id, "client_id": body.client_id, "role": body.role}


@router.delete("/users/{user_id}/roles/{client_id}/{role}", status_code=204)
async def api_unassign_user_role(
    user_id: str, client_id: str, role: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(UserRoleAssignment).where(
            UserRoleAssignment.user_id == uuid.UUID(user_id),
            UserRoleAssignment.client_id == client_id,
            UserRoleAssignment.role == role,
        )
    )
    assignment = result.scalar_one_or_none()
    if assignment is None:
        raise HTTPException(404, "not_assigned")
    await db.delete(assignment)
    await db.commit()
    log_event("user_role_unassigned", user_id=user_id, client_id=client_id, role=role, admin_id=str(admin.id))


# --- Users ---


@router.get("/users")
async def api_list_users(
    pool: str | None = None,
    client: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 50,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    page_size = max(1, min(page_size, 200))
    page = max(1, page)

    base = (
        select(User, Client.client_name, UserPool.name)
        .join(Client, User.client_id == Client.client_id)
        .outerjoin(UserPool, Client.user_pool_id == UserPool.id)
        .order_by(User.email, User.client_id)
    )
    if pool:
        base = base.where(UserPool.name == pool)
    if client:
        base = base.where(User.client_id == client)
    if search:
        q = f"%{search.strip()}%"
        from sqlalchemy import or_
        base = base.where(
            or_(
                User.email.ilike(q),
                User.first_name.ilike(q),
                User.last_name.ilike(q),
                User.username.ilike(q),
                Client.client_name.ilike(q),
                User.client_id.ilike(q),
            )
        )

    total: int = (await db.scalar(
        select(func.count()).select_from(base.subquery())
    )) or 0

    rows = (await db.execute(base.offset((page - 1) * page_size).limit(page_size))).all()
    return {
        "items": [_user_json(u, client_name, pool_name) for u, client_name, pool_name in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, -(-total // page_size)),  # ceiling division
    }


class CreateUserBody(BaseModel):
    email: str
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    phone: str | None = None
    password: str
    confirm_password: str
    client_id: str  # the application to add this user to
    email_verified: bool = True
    team_ids: list[str] = []  # put them straight into these teams


@router.post("/users", status_code=201)
async def api_create_user(
    body: CreateUserBody,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    if body.password != body.confirm_password:
        raise HTTPException(400, "Passwords do not match")
    if problem := await check_new_password(body.password, email=body.email):
        raise HTTPException(400, problem)

    body.email = normalize_email(body.email)
    app_client = (await db.execute(select(Client).where(Client.client_id == body.client_id))).scalar_one_or_none()
    if app_client is None:
        raise HTTPException(400, f"Application '{body.client_id}' not found")

    # Across the app's whole login group: one person, one account there.
    if await email_taken(db, body.email, app_client):
        raise HTTPException(400, f"'{body.email}' already has an account in this application's login group")

    user = User(
        client_id=body.client_id,
        email=body.email,
        username=body.username or None,
        first_name=body.first_name or None,
        last_name=body.last_name or None,
        phone=body.phone or None,
        password_hash=await hash_password_async(body.password),
        email_verified=body.email_verified,
    )
    db.add(user)
    await db.flush()
    if app_client.restrict_access:
        # Same as someone signing up there: they can use the app they were added to.
        db.add(ClientAccessGrant(client_id=app_client.client_id, user_id=user.id))
    for team_id in set(body.team_ids):
        try:
            team = await db.get(Team, uuid.UUID(team_id))
        except ValueError:
            team = None
        if team is None:
            raise HTTPException(400, "One of the chosen teams no longer exists")
        db.add(TeamMember(team_id=team.id, user_id=user.id))
    pool = await db.get(UserPool, app_client.user_pool_id) if app_client.user_pool_id else None
    await upsert_contact(
        db,
        email=body.email,
        pool_name=pool.name if pool else None,
        app_name=app_client.client_name or app_client.client_id,
    )
    await db.commit()
    await db.refresh(user)
    log_event("user_created", user_id=str(user.id), email=user.email, client_id=user.client_id, admin_id=str(admin.id))

    if not body.email_verified:
        token = await create_email_verification_token(redis, str(user.id), user.email)
        await send_verification_email(redis, user.email, token)

    return _user_json(user, app_client.client_name, pool.name if pool else None)


@router.post("/users/{user_id}/toggle-status")
async def api_toggle_user_status(
    user_id: str,
    request: Request,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    user = await db.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(404, "unknown_user")

    user.status = "disabled" if user.status == "active" else "active"
    await db.commit()
    if user.status == "disabled":
        await revoke_all_sessions_for_user(redis, str(user.id))
        await revoke_all_refresh_tokens_for_user(db, redis, str(user.id))
    log_event("user_" + user.status, user_id=str(user.id), email=user.email, admin_id=str(admin.id))

    row = (
        await db.execute(
            select(Client.client_name, UserPool.name)
            .outerjoin(UserPool, Client.user_pool_id == UserPool.id)
            .where(Client.client_id == user.client_id)
        )
    ).first()
    return _user_json(user, row[0] if row else user.client_id, row[1] if row else None)


class EditUserBody(BaseModel):
    email: str
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    phone: str | None = None
    client_id: str = ""  # blank = leave their current application unchanged


@router.patch("/users/{user_id}")
async def api_edit_user(
    user_id: str,
    body: EditUserBody,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    user = await db.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(404, "unknown_user")

    target_client_id = user.client_id
    target_client = None
    if body.client_id.strip():
        target_client = (
            await db.execute(select(Client).where(Client.client_id == body.client_id.strip()))
        ).scalar_one_or_none()
        if target_client is None:
            raise HTTPException(400, f"Application '{body.client_id}' not found")
        target_client_id = target_client.client_id
    else:
        target_client = (
            await db.execute(select(Client).where(Client.client_id == user.client_id))
        ).scalar_one_or_none()

    body.email = normalize_email(body.email)
    # Their app's row can be missing (an app deleted from under them); then
    # compare against that app_id alone.
    scope = target_client or Client(client_id=target_client_id, user_pool_id=None)
    if await email_taken(db, body.email, scope, except_user=user.id):
        raise HTTPException(400, f"'{body.email}' already has an account in that application's login group")

    client_changed = target_client_id != user.client_id
    email_changed = body.email != user.email
    if email_changed:
        # The new address hasn't been confirmed by anyone; an app that
        # requires a verified email will ask them to confirm it.
        user.email_verified = False
        log_event("user_email_changed", user_id=str(user.id), email=body.email, admin_id=str(admin.id))
    user.email = body.email
    user.username = body.username or None
    user.first_name = body.first_name or None
    user.last_name = body.last_name or None
    user.phone = body.phone or None
    user.client_id = target_client_id
    await db.commit()

    if email_changed:
        # Links already mailed to the old address must stop working: they
        # would let whoever reads that mailbox set this account's password,
        # or mark the new address as verified.
        await revoke_recovery_tokens(redis, str(user.id))
    if client_changed:
        await revoke_all_sessions_for_user(redis, str(user.id))
        await revoke_all_refresh_tokens_for_user(db, redis, str(user.id))
        log_event("user_client_changed", user_id=user_id, admin_id=str(admin.id))

    pool = await db.get(UserPool, target_client.user_pool_id) if target_client and target_client.user_pool_id else None
    return _user_json(user, target_client.client_name if target_client else user.client_id, pool.name if pool else None)


async def _hard_delete_user(db: AsyncSession, redis: Redis, user: User) -> None:
    """Cascade-delete all rows pointing at this user then hard-delete the user row."""
    uid = user.id
    for model, col in [
        (UserRoleAssignment, UserRoleAssignment.user_id),
        (ClientAccessGrant, ClientAccessGrant.user_id),
        (TeamMember, TeamMember.user_id),
        (Consent, Consent.user_id),
        (WebAuthnCredential, WebAuthnCredential.user_id),
    ]:
        await db.execute(delete(model).where(col == uid))
    await revoke_all_sessions_for_user(redis, str(uid))
    await revoke_all_refresh_tokens_for_user(db, redis, str(uid))
    await db.delete(user)


@router.delete("/users/{user_id}", status_code=204)
async def api_delete_user(
    user_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    user = await db.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(404, "unknown_user")
    email = user.email
    await _hard_delete_user(db, redis, user)
    await db.commit()
    log_event("user_deleted", user_id=user_id, email=email, admin_id=str(admin.id))


@router.post("/users/{user_id}/sign-out", status_code=204)
async def api_sign_out_user(
    user_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    user = await db.get(User, uuid.UUID(user_id))
    if user is not None:
        await revoke_all_sessions_for_user(redis, str(user.id))
        await revoke_all_refresh_tokens_for_user(db, redis, str(user.id))
        log_event("user_signed_out_by_admin", user_id=str(user.id), admin_id=str(admin.id))


@router.post("/users/{user_id}/send-reset")
async def api_send_password_reset(
    user_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """`emailed` is false when the link is waiting on the Dashboard instead."""
    user = await db.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(404, "unknown_user")
    token = await create_password_reset_token(redis, str(user.id), user.email)
    return {"emailed": await send_password_reset_email(redis, user.email, token)}


@router.post("/users/{user_id}/mark-verified")
async def api_mark_email_verified(
    user_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """For someone whose email you've confirmed another way."""
    user = await db.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(404, "unknown_user")
    user.email_verified = True
    await db.commit()
    # Any verification link still waiting on the Dashboard is no longer needed.
    for held in await held_links(redis):
        if held["kind"] == "email_verification" and held["email"] == user.email:
            await dismiss_held_link(redis, held["id"])
    log_event("email_verified", user_id=str(user.id), email=user.email, client_id=user.client_id, admin_id=str(admin.id))
    row = (
        await db.execute(
            select(Client.client_name, UserPool.name)
            .outerjoin(UserPool, Client.user_pool_id == UserPool.id)
            .where(Client.client_id == user.client_id)
        )
    ).first()
    return _user_json(user, row[0] if row else user.client_id, row[1] if row else None)


@router.post("/users/{user_id}/send-verification")
async def api_send_verification(
    user_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """`emailed` is false when the link is waiting on the Dashboard instead."""
    user = await db.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(404, "unknown_user")
    token = await create_email_verification_token(redis, str(user.id), user.email)
    return {"emailed": await send_verification_email(redis, user.email, token)}


# --- Analytics ---


@router.get("/analytics")
async def api_analytics(
    days: int = 30,
    client_id: str | None = None,
    user: str | None = None,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    result = await analytics(db, min(max(days, 1), 365), client_id=client_id or None, user=user or None)
    names = dict((await db.execute(select(Client.client_id, Client.client_name))).all())
    for row in result["applications"]:
        row["client_name"] = names.get(row["client_id"])
    return result


# --- Emails that couldn't be sent ---


@router.get("/email-links")
async def api_held_email_links(admin: AdminUser = Depends(require_admin), redis: Redis = Depends(get_redis)):
    """Reset and verification links that couldn't be emailed (see app/email.py)."""
    return {"smtp_configured": is_smtp_configured(), "links": await held_links(redis)}


@router.delete("/email-links/{held_id}", status_code=204)
async def api_dismiss_email_link(
    held_id: str, admin: AdminUser = Depends(require_admin), redis: Redis = Depends(get_redis)
):
    await dismiss_held_link(redis, held_id)


# --- Live updates ---

_STREAM_HEARTBEAT_SECONDS = 15
_STREAM_SESSION_CHECK_SECONDS = 30


@router.get("/stream")
async def api_stream(
    request: Request,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """Activity log events as they happen (Server-Sent Events), so open
    console pages update without a refresh. Ends when the admin signs out."""
    session_id = request.cookies.get(get_settings().admin_session_cookie_name)
    admin_emails = await _admin_emails(db)
    # Nothing below needs the database; don't hold a connection open as long
    # as the page is.
    await db.close()

    async def events():
        pubsub = redis.pubsub()
        await pubsub.subscribe(LIVE_CHANNEL)
        last_check = time.monotonic()
        try:
            yield "retry: 3000\n\n"
            while not await request.is_disconnected():
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=_STREAM_HEARTBEAT_SECONDS)
                if message and message["type"] == "message":
                    [event] = _format_events([json.loads(message["data"])], admin_emails)
                    yield f"data: {json.dumps(event, default=str)}\n\n"
                else:
                    yield ": still here\n\n"
                if time.monotonic() - last_check > _STREAM_SESSION_CHECK_SECONDS:
                    if await get_session_user(redis, session_id) is None:
                        return
                    last_check = time.monotonic()
        finally:
            await pubsub.unsubscribe(LIVE_CHANNEL)
            await pubsub.aclose()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        # X-Accel-Buffering: nginx passes each event on instead of buffering.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- Audit log ---


@router.get("/audit")
async def api_audit_log(
    before: float | None = None,
    outcome: str | None = None,
    q: str | None = None,
    limit: int = 100,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Newest first. Pass the last entry's `ts` as `before` for the next page."""
    return _format_events(
        await recent_events(db, min(max(limit, 1), 500), before=before, outcome=outcome, search=q), await _admin_emails(db)
    )


# --- Admin's own account ---


class ChangePasswordBody(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str


@router.post("/account/password")
async def api_change_password(
    request: Request,
    body: ChangePasswordBody,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    # Counts toward the lockout, so a stolen admin session can't guess it.
    await _check_admin_password(redis, admin, body.current_password)
    if body.new_password != body.confirm_password:
        raise HTTPException(400, "New passwords do not match")
    if problem := await check_new_password(body.new_password, email=admin.email):
        raise HTTPException(400, problem)

    admin.password_hash = await hash_password_async(body.new_password)
    admin.must_change_password = False
    await db.commit()
    await _end_other_admin_sessions(request, redis, admin)
    return _admin_json(admin)



def _future(when: datetime | None) -> datetime | None:
    """An end time for access: must be in the future; read as UTC if no zone."""
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if when <= datetime.now(timezone.utc):
        raise HTTPException(400, "The end date must be in the future")
    return when


# --- Composite roles ---


@router.get("/clients/{client_id}/role-includes")
async def api_role_includes(client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """{role: [roles it includes]} for every role of this app that includes others."""
    rows = await db.execute(
        select(ClientRoleInclude.role, ClientRoleInclude.includes)
        .where(ClientRoleInclude.client_id == client_id)
        .order_by(ClientRoleInclude.role, ClientRoleInclude.includes)
    )
    result: dict[str, list[str]] = {}
    for role, inc in rows.all():
        result.setdefault(role, []).append(inc)
    return result


class RoleIncludesBody(BaseModel):
    includes: list[str]


@router.put("/clients/{client_id}/roles/{name}/includes")
async def api_set_role_includes(
    client_id: str, name: str, body: RoleIncludesBody, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    """Holding `name` also gives each of `includes` (and whatever they include)."""
    defined = {
        r for (r,) in (await db.execute(select(ClientRole.name).where(ClientRole.client_id == client_id))).all()
    }
    if name not in defined:
        raise HTTPException(404, "unknown_role")
    wanted = set(body.includes) - {name}
    unknown = wanted - defined
    if unknown:
        raise HTTPException(400, f"This app has no role called '{sorted(unknown)[0]}'")
    # Refuse a loop (admin includes editor includes admin): it would make
    # every role in it the same thing, which is never what was meant.
    graph: dict[str, set[str]] = {}
    for role, inc in (
        await db.execute(select(ClientRoleInclude.role, ClientRoleInclude.includes).where(ClientRoleInclude.client_id == client_id))
    ).all():
        graph.setdefault(role, set()).add(inc)
    graph[name] = wanted
    seen, todo = set(), list(wanted)
    while todo:
        role = todo.pop()
        if role == name:
            raise HTTPException(400, f"That would make '{name}' include itself")
        if role not in seen:
            seen.add(role)
            todo.extend(graph.get(role, ()))
    await db.execute(delete(ClientRoleInclude).where(ClientRoleInclude.client_id == client_id, ClientRoleInclude.role == name))
    db.add_all(ClientRoleInclude(client_id=client_id, role=name, includes=inc) for inc in sorted(wanted))
    await db.commit()
    log_event("client_role_includes_changed", client_id=client_id, role=name, includes=sorted(wanted), admin_id=str(admin.id))
    return {"role": name, "includes": sorted(wanted)}


# --- Login group options ---


@router.post("/pools/{name}/toggle-restrict-new-apps")
async def api_toggle_restrict_new_apps(name: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    pool = (await db.execute(select(UserPool).where(UserPool.name == name))).scalar_one_or_none()
    if pool is None:
        raise HTTPException(404, "unknown_pool")
    pool.restrict_new_apps = not pool.restrict_new_apps
    await db.commit()
    log_event("pool_restrict_new_apps_" + ("on" if pool.restrict_new_apps else "off"), pool_name=name, admin_id=str(admin.id))
    return _pool_json(pool)


# --- Access review ---


@router.get("/clients/{client_id}/access-review")
async def api_access_review(client_id: str, admin: AdminUser = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """Everyone who can sign in to this app right now, and why -- for an
    audit, or to answer "how did they get in?"."""
    from app.auth.teams import parent_map

    client = (await db.execute(select(Client).where(Client.client_id == client_id))).scalar_one_or_none()
    if client is None:
        raise HTTPException(404, "unknown_client")
    await bypass_tenant_rls(db)
    apps = (
        select(Client.client_id).where(Client.user_pool_id == client.user_pool_id)
        if client.user_pool_id
        else select(Client.client_id).where(Client.client_id == client.client_id)
    )
    people = (
        await db.execute(select(User).where(User.client_id.in_(apps)).order_by(User.email))
    ).scalars().all()
    now = datetime.now(timezone.utc)

    def live(expires):
        if expires is None:
            return True
        return (expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)) > now

    grants = {
        uid: exp
        for uid, exp in (
            await db.execute(
                select(ClientAccessGrant.user_id, ClientAccessGrant.expires_at).where(ClientAccessGrant.client_id == client_id)
            )
        ).all()
        if live(exp)
    }
    teams = dict((await db.execute(select(Team.id, Team.name))).all())
    parents = await parent_map(db)
    giving = {t for (t,) in (await db.execute(select(TeamAppAccess.team_id).where(TeamAppAccess.client_id == client_id))).all()}
    memberships: dict[uuid.UUID, list[tuple[uuid.UUID, datetime | None]]] = {}
    for team_id, user_id, exp in (await db.execute(select(TeamMember.team_id, TeamMember.user_id, TeamMember.expires_at))).all():
        if live(exp):
            memberships.setdefault(user_id, []).append((team_id, exp))

    rows = []
    for u in people:
        reasons: list[dict] = []
        if not client.restrict_access:
            reasons.append({"kind": "open", "label": "Everyone in the login group" if client.user_pool_id else "Own account"})
        else:
            if u.id in grants:
                exp = grants[u.id]
                reasons.append({"kind": "direct", "label": "Let in directly", "expires_at": exp.isoformat() if exp else None})
            for team_id, exp in memberships.get(u.id, []):
                chain, cur = [], team_id
                while cur is not None and cur not in chain:
                    chain.append(cur)
                    cur = parents.get(cur)
                hit = next((t for t in chain if t in giving), None)
                if hit is not None:
                    label = teams[hit] if hit == team_id else f"{teams[team_id]} (inside {teams[hit]})"
                    reasons.append({"kind": "team", "label": label, "expires_at": exp.isoformat() if exp else None})
        if not reasons:
            continue
        rows.append(
            {
                "user_id": str(u.id),
                "email": u.email,
                "name": " ".join(p for p in (u.first_name, u.last_name) if p),
                "active": u.status == "active",
                "reasons": reasons,
            }
        )
    return {"client_id": client_id, "restricted": client.restrict_access, "people": rows}


# --- Two-step sign-in for admins ---


class PasswordBody(BaseModel):
    current_password: str


class CodeBody(BaseModel):
    code: str


class DisableMfaBody(BaseModel):
    current_password: str
    code: str


# Password and code re-checks made from inside a signed-in admin session.
# Only that session's holder can trip it, so it's kept apart from the
# sign-in counter (which strangers can feed).
ADMIN_REAUTH_SCOPE = "admin-reauth"


async def _end_other_admin_sessions(request: Request, redis: Redis, admin: AdminUser) -> None:
    """After the admin changes how they sign in, any other session -- perhaps
    the one they're worried about -- stops working. This one stays."""
    current = request.cookies.get(get_settings().admin_session_cookie_name) or ""
    await revoke_other_sessions(redis, str(admin.id), current)
    log_event("admin_other_sessions_revoked", admin_id=str(admin.id))


async def _check_admin_password(redis: Redis, admin: AdminUser, password: str) -> None:
    if await is_locked(redis, ADMIN_REAUTH_SCOPE, admin.email):
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")
    if not await verify_password_async(password, admin.password_hash):
        await record_failure(redis, ADMIN_REAUTH_SCOPE, admin.email)
        raise HTTPException(400, "Current password is incorrect")


@router.get("/account/mfa")
async def api_admin_mfa(admin: AdminUser = Depends(require_admin)):
    return {"enabled": bool(admin.mfa_secret), "recovery_left": len(admin.mfa_recovery_codes or [])}


@router.post("/account/mfa/setup")
async def api_admin_mfa_setup(
    body: PasswordBody, admin: AdminUser = Depends(require_admin), redis: Redis = Depends(get_redis)
):
    if admin.mfa_secret:
        raise HTTPException(400, "Two-step sign-in is already on")
    await _check_admin_password(redis, admin, body.current_password)
    secret = await mfa.start_setup(redis, f"admin:{admin.id}")
    uri = mfa.provisioning_uri(secret, admin.email, f"{get_settings().webauthn_rp_name} admin")
    return {"secret": secret, "qr_svg": mfa.qr_svg(uri)}


@router.post("/account/mfa/enable")
async def api_admin_mfa_enable(
    request: Request,
    body: CodeBody,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    owner = f"admin:{admin.id}"
    secret = await mfa.pending_secret(redis, owner)
    if admin.mfa_secret or not secret:
        raise HTTPException(400, "Start the setup again")
    if not await mfa.check_code(redis, owner, secret, body.code):
        await record_failure(redis, ADMIN_REAUTH_SCOPE, admin.email)
        raise HTTPException(400, "That code didn't match. Try the newest one.")
    codes, hashes = mfa.new_recovery_codes()
    admin.mfa_secret, admin.mfa_recovery_codes = secret, hashes
    await db.commit()
    await mfa.finish_setup(redis, owner)
    await _end_other_admin_sessions(request, redis, admin)
    log_event("admin_mfa_enabled", admin_id=str(admin.id))
    return {"recovery_codes": codes}


@router.post("/account/mfa/disable")
async def api_admin_mfa_disable(
    request: Request,
    body: DisableMfaBody,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    if not admin.mfa_secret:
        return {"enabled": False}
    await _check_admin_password(redis, admin, body.current_password)
    if not await _admin_second_factor(db, redis, admin, body.code):
        await record_failure(redis, ADMIN_REAUTH_SCOPE, admin.email)
        raise HTTPException(400, "That code didn't match")
    admin.mfa_secret, admin.mfa_recovery_codes = None, None
    await db.commit()
    await _end_other_admin_sessions(request, redis, admin)
    log_event("admin_mfa_disabled", level=logging.WARNING, admin_id=str(admin.id))
    return {"enabled": False}


@router.post("/account/mfa/recovery-codes")
async def api_admin_mfa_recovery_codes(
    request: Request,
    body: PasswordBody,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    if not admin.mfa_secret:
        raise HTTPException(400, "Two-step sign-in is off")
    await _check_admin_password(redis, admin, body.current_password)
    codes, hashes = mfa.new_recovery_codes()
    admin.mfa_recovery_codes = hashes
    await db.commit()
    await _end_other_admin_sessions(request, redis, admin)
    log_event("admin_mfa_recovery_codes_renewed", admin_id=str(admin.id))
    return {"recovery_codes": codes}


@router.post("/users/{user_id}/reset-mfa")
async def api_reset_user_mfa(
    user_id: str,
    admin: AdminUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """For someone who lost their phone and their recovery codes."""
    await bypass_tenant_rls(db)
    user = await db.get(User, uuid.UUID(user_id))
    if user is None:
        raise HTTPException(404, "unknown_user")
    user.mfa_secret, user.mfa_recovery_codes = None, None
    await db.commit()
    # Anyone holding their sessions shouldn't keep them past a reset.
    await revoke_all_sessions_for_user(redis, str(user.id))
    await revoke_all_refresh_tokens_for_user(db, redis, str(user.id))
    log_event("user_mfa_reset", level=logging.WARNING, user_id=user_id, email=user.email, admin_id=str(admin.id))
    return {"mfa_enabled": False}
