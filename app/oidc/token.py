import functools
import logging
import time
import uuid

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import client_ip, log_event
from app.config import get_settings
from app.auth.teams import roles_for
from app.db.models import Resource, User
from app.db.redis_client import get_redis
from app.db.session import get_db
from app.db.tenant import bypass_tenant_rls
from app.middleware.rate_limit import limiter
from app.oidc.clients import client_auth, get_and_validate_client
from app.oidc.errors import Refused
from app.oidc.id_token import mint_id_token
from app.oidc.pkce import verify_pkce
from app.oidc.refresh import issue_refresh_token, validate_and_rotate_refresh_token
from app.oidc.scope import resolve_scope
from app.oidc.tokens import mint_access_token

router = APIRouter()

CODE_KEY_PREFIX = "code:"


def _log_refusals(endpoint):
    """Every refused /token request goes to the log with its reason: the
    response only carries the bare OAuth error, and an app that keeps
    failing (a refresh that never works, a code redeemed twice) is
    otherwise invisible from the server side."""

    @functools.wraps(endpoint)
    async def wrapper(*args, **kwargs):
        try:
            return await endpoint(*args, **kwargs)
        except HTTPException as exc:
            if exc.status_code < 500:
                request: Request = kwargs["request"]
                try:
                    caller, _ = client_auth(request, kwargs.get("client_id"), None)
                except HTTPException:
                    caller = kwargs.get("client_id")
                log_event(
                    "token_refused",
                    level=logging.WARNING,
                    grant_type=kwargs.get("grant_type"),
                    client_id=caller,
                    error=str(exc.detail),
                    reason=getattr(exc, "reason", None),
                    ip=client_ip(request),
                )
            raise

    return wrapper


@router.post("/token")
@limiter.limit(get_settings().rate_limit_token)
@_log_refusals
async def token_endpoint(
    request: Request,
    grant_type: str = Form(...),
    code: str | None = Form(None),
    code_verifier: str | None = Form(None),
    redirect_uri: str | None = Form(None),
    refresh_token: str | None = Form(None),
    client_id: str | None = Form(None),
    client_secret: str | None = Form(None),
    resource: str | None = Form(None),
    scope: str = Form(""),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    client_id, client_secret = client_auth(request, client_id, client_secret)
    client = await get_and_validate_client(db, client_id, client_secret, request)
    if grant_type not in client.grant_types:
        raise Refused("unauthorized_client", "this application isn't allowed this grant_type")
    if grant_type == "client_credentials" and (
        client.registration_method in ("dcr", "cimd")
        or (client.client_type != "confidential" and not client.mtls_cert_thumbprint)
    ):
        # Talking to the server as itself needs proof of being this client --
        # a secret or a certificate. Also covers clients registered before
        # /register (or the admin create form) stopped allowing it.
        raise Refused("unauthorized_client", "only an application with a secret or certificate may use client_credentials")
    session_ttl = client.session_ttl_seconds
    auth_time: int | None = None
    nonce: str | None = None
    sid: str | None = None

    if grant_type == "authorization_code":
        if not code:
            raise HTTPException(400, "invalid_request")
        # Read and delete in one step, so two concurrent requests can't both
        # redeem the same code.
        key = f"{CODE_KEY_PREFIX}{code}"
        async with redis.pipeline(transaction=True) as pipe:
            auth_code, _ = await pipe.hgetall(key).delete(key).execute()
        if not auth_code or auth_code["client_id"] != client_id:
            raise Refused("invalid_grant", "authorization code unknown, expired, already used, or issued to another application")

        if redirect_uri and redirect_uri != auth_code["redirect_uri"]:
            raise Refused("invalid_grant", "redirect_uri differs from the one the code was issued for")
        if not verify_pkce(auth_code["code_challenge"], code_verifier):
            raise Refused("invalid_grant", "code_verifier doesn't match the code_challenge (PKCE)")

        subject = auth_code["user_id"]
        resource = auth_code["resource"]
        scope = auth_code["scope"]
        auth_time = int(auth_code["auth_time"]) if auth_code.get("auth_time") else None
        nonce = auth_code.get("nonce") or None
        sid = auth_code.get("sid") or None

    elif grant_type == "client_credentials":
        if not resource:
            raise HTTPException(400, "invalid_request: resource is required")
        subject = client_id
        scope = resolve_scope(scope, client.allowed_scope)

    elif grant_type == "refresh_token":
        if not refresh_token:
            raise HTTPException(400, "invalid_request")
        rt = await validate_and_rotate_refresh_token(db, redis, refresh_token, client_id)
        subject = rt["user_id"]
        # A refresh token only renews access to the API it was issued for --
        # never a way to get a token for some other API.
        if resource and resource != rt["resource"]:
            raise HTTPException(400, "invalid_target")
        resource = rt["resource"]
        scope = resolve_scope(scope, rt["scope"])
        auth_time = rt["auth_time"]
        sid = rt.get("sid")
        # The application's sign-in timeout has passed (it may have been
        # shortened since this token was issued) -- the user has to log in.
        if session_ttl and auth_time is None:
            # Issued before sign-in times were recorded: there's no way to
            # tell how old the sign-in is, so the timeout can't be honoured
            # -- the user signs in again (once).
            raise Refused("invalid_grant", "refresh token predates recorded sign-in times and the application has a sign-in timeout")
        if auth_time and session_ttl and time.time() > auth_time + session_ttl:
            raise Refused("invalid_grant", "the application's sign-in timeout has passed")

    else:
        raise HTTPException(400, "unsupported_grant_type")

    user = None
    if grant_type != "client_credentials":
        # A user disabled after issuing this code/refresh token shouldn't be
        # able to keep minting access tokens from it. set_tenant_pool is
        # called here, not earlier, since the refresh_token branch above
        # commits (rotating the token), which resets the transaction-scoped
        # RLS context set before it.
        await bypass_tenant_rls(db)
        user = await db.get(User, uuid.UUID(subject))
        if user is None or user.status != "active":
            raise Refused("invalid_grant", "the account is disabled or no longer exists")
        # Access taken away after sign-in (moved out of the login group, or
        # removed from a restricted app's allow-list) stops new tokens too,
        # not just new sign-ins.
        from app.oidc.authorize import _has_client_access, _user_can_access_client

        if not await _user_can_access_client(db, user, client) or (
            client.restrict_access and not await _has_client_access(db, client_id, subject)
        ):
            raise Refused("invalid_grant", "the person no longer has access to this application")

    if resource:
        # Only gates a resource an admin explicitly catalogued and then
        # explicitly disabled -- an unregistered `resource` value is
        # unaffected, same as always (registration here has never been
        # required, only now optionally enforceable once it exists).
        registered = (await db.execute(select(Resource).where(Resource.resource_id == resource))).scalar_one_or_none()
        if registered is not None and not registered.enabled:
            raise HTTPException(400, "invalid_target: resource is disabled")

    # Re-read on every refresh, so an app sees a newly verified email at the
    # next token refresh.
    roles = None
    if user is not None and client.roles_enabled:
        roles = await roles_for(db, client_id, user.id)
    access_token, expires_in = mint_access_token(
        sub=subject,
        aud=resource,
        client_id=client_id,
        scope=scope,
        email_verified=user.email_verified if user is not None else None,
        roles=roles,
        roles_claim=client.roles_claim or "roles",
        ttl=client.access_token_ttl_seconds,
    )
    log_event(
        "token_issued",
        grant_type=grant_type,
        client_id=client_id,
        subject=subject,
        resource=resource,
        scope=scope,
        ip=client_ip(request),
    )

    response = {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": expires_in,
        "scope": scope,
    }
    if user is not None and "openid" in scope.split():
        response["id_token"] = mint_id_token(
            user=user,
            client_id=client_id,
            scope=scope,
            access_token=access_token,
            auth_time=auth_time,
            nonce=nonce,
            sid=sid,
            roles=roles,
            roles_claim=client.roles_claim or "roles",
            ttl=client.access_token_ttl_seconds,
        )

    if grant_type != "client_credentials":
        response["refresh_token"] = await issue_refresh_token(
            db, redis, subject, client_id, resource, scope=scope, auth_time=auth_time, max_age=session_ttl, sid=sid,
            ttl=client.refresh_token_ttl_seconds,
        )

    return response
