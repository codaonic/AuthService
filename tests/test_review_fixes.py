"""Fixes from the external security review."""

import time
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest
from sqlalchemy import select

from app.db.models import AdminUser, Client, User
from tests.helpers import create_admin, create_client, create_resource, create_user, extract_hidden_value, make_pkce_pair

REDIRECT_URI = "https://client.example.com/callback"
RESOURCE = "https://api.example.com"
PASSWORD = "bo-password-123"


async def _setup(db_session, **client_opts):
    await create_resource(db_session, resource_id=RESOURCE)
    await create_client(db_session, client_id="shop", redirect_uris=(REDIRECT_URI,))
    shop = (await db_session.execute(select(Client).where(Client.client_id == "shop"))).scalar_one()
    for k, v in client_opts.items():
        setattr(shop, k, v)
    await db_session.commit()


async def _authorize(client, **extra):
    params = {
        "response_type": "code",
        "client_id": "shop",
        "redirect_uri": REDIRECT_URI,
        "resource": RESOURCE,
        "code_challenge": make_pkce_pair()[1],
        "code_challenge_method": "S256",
        **extra,
    }
    return await client.get("/authorize", params=params)


def _flow(resp):
    return extract_hidden_value(resp.text, "flow_id")


# --- 1. /consent can't skip the sign-in checks ---


@pytest.mark.asyncio
async def test_consent_cannot_skip_the_verified_email_check(client, db_session):
    """Review PoC 1: unverified user, app requires a verified email."""
    await _setup(db_session, require_verified_email=True)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    flow_id = _flow(await _authorize(client))
    page = await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD})
    assert "Check your email" in page.text

    resp = await client.post("/consent", data={"flow_id": flow_id, "approve": "true"})
    assert resp.status_code == 400 and "code=" not in resp.headers.get("location", "")


@pytest.mark.asyncio
async def test_consent_cannot_skip_a_sign_out(client, db_session):
    """Review PoC 2: signed out of this app, a fresh flow + /consent must not give tokens."""
    await _setup(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    flow_id = _flow(await _authorize(client))
    await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD})
    await client.get("/logout", params={"client_id": "shop"})

    flow_id = _flow(await _authorize(client))  # shows the login page again
    resp = await client.post("/consent", data={"flow_id": flow_id, "approve": "true"})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_normal_consent_still_works(client, db_session):
    await _setup(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    flow_id = _flow(await _authorize(client))
    await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD})
    resp = await client.post("/consent", data={"flow_id": flow_id, "approve": "true"})
    assert resp.status_code == 303 and "code=" in resp.headers["location"]


# --- 2. Two-step sign-in can be turned on, and works ---


async def _signed_in(client, db_session):
    await _setup(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    flow_id = _flow(await _authorize(client))
    await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD})


async def _enable_mfa(client, db_session, redis_client):
    await client.post("/account/mfa/setup", data={"current_password": PASSWORD})
    user = (await db_session.execute(select(User))).scalar_one()
    secret = await redis_client.get(f"totp_setup:user:{user.id}")
    page = await client.post("/account/mfa/enable", data={"code": pyotp.TOTP(secret).now()})
    assert "Two-step sign-in is on" in page.text
    codes = [line.strip() for line in page.text.split('<pre class="recovery-codes">')[1].split("</pre>")[0].splitlines() if line.strip()]
    await db_session.refresh(user)
    return user, secret, codes


async def _login(client, code=""):
    flow_id = _flow(await _authorize(client, prompt="login"))
    return await client.post(
        "/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD, "totp_code": code}
    )


@pytest.mark.asyncio
async def test_people_can_turn_on_two_step_sign_in(client, db_session, redis_client):
    await _signed_in(client, db_session)
    user, secret, codes = await _enable_mfa(client, db_session, redis_client)
    assert user.mfa_secret and len(codes) == 10

    assert "Code from your authenticator app" in (await _login(client)).text  # asked for a code
    code = pyotp.TOTP(secret).now()
    redis_client_key = f"totp_used:user:{user.id}:{code}"
    await redis_client.delete(redis_client_key)  # the enable step used this window's code
    assert (await _login(client, code)).status_code == 200
    assert (await _login(client, code)).status_code == 401  # the same code works once


@pytest.mark.asyncio
async def test_a_recovery_code_works_once(client, db_session, redis_client):
    await _signed_in(client, db_session)
    _, _, codes = await _enable_mfa(client, db_session, redis_client)
    assert (await _login(client, codes[0].lower())).status_code == 200
    assert (await _login(client, codes[0])).status_code == 401


@pytest.mark.asyncio
async def test_setting_up_needs_the_password(client, db_session):
    await _signed_in(client, db_session)
    page = await client.post("/account/mfa/setup", data={"current_password": "wrong"})
    assert page.status_code == 400 and "incorrect" in page.text


@pytest.mark.asyncio
async def test_admin_can_reset_someones_two_step_sign_in(client, db_session, redis_client):
    await _signed_in(client, db_session)
    user, _, _ = await _enable_mfa(client, db_session, redis_client)
    await create_admin(db_session)
    await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    assert (await client.post(f"/admin/api/users/{user.id}/reset-mfa")).json() == {"mfa_enabled": False}


@pytest.mark.asyncio
async def test_admins_have_two_step_sign_in(client, db_session, redis_client):
    await create_admin(db_session)
    creds = {"email": "admin@example.com", "password": "admin-password!"}
    await client.post("/admin/api/login", json=creds)
    setup = (await client.post("/admin/api/account/mfa/setup", json={"current_password": "admin-password!"})).json()
    assert setup["qr_svg"].startswith("<svg")
    codes = (await client.post("/admin/api/account/mfa/enable", json={"code": pyotp.TOTP(setup["secret"]).now()})).json()
    assert len(codes["recovery_codes"]) == 10

    client.cookies.clear()
    assert (await client.post("/admin/api/login", json=creds)).json()["detail"] == "mfa_required"
    assert (await client.post("/admin/api/login", json={**creds, "code": "000000"})).status_code == 401
    ok = await client.post("/admin/api/login", json={**creds, "code": codes["recovery_codes"][0]})
    assert ok.status_code == 200 and ok.json()["mfa_enabled"] is True


# --- 5. OAuth-shaped errors ---


@pytest.mark.asyncio
async def test_token_errors_follow_the_oauth_spec(client, db_session):
    await _setup(db_session)
    resp = await client.post("/token", data={"grant_type": "authorization_code", "code": "nope", "client_id": "shop"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant" and resp.json()["detail"] == "invalid_grant"
    assert resp.headers["cache-control"] == "no-store"

    missing = await client.post("/token", data={"client_id": "shop"})
    assert missing.status_code == 400 and missing.json()["error"] == "invalid_request"

    unknown = await client.post("/token", data={"grant_type": "client_credentials", "client_id": "ghost"})
    assert unknown.status_code == 401 and unknown.json()["error"] == "invalid_client"


# --- 6. resource is optional ---


@pytest.mark.asyncio
async def test_authorize_without_resource_gives_an_app_token(client, db_session):
    await _setup(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    verifier, challenge = make_pkce_pair()
    page = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": "shop",
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "openid",
        },
    )
    flow_id = _flow(page)
    resp = await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD})
    resp = await client.post("/consent", data={"flow_id": flow_id, "approve": "true"})
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    tokens = (
        await client.post(
            "/token",
            data={"grant_type": "authorization_code", "code": code, "code_verifier": verifier, "client_id": "shop"},
        )
    ).json()
    info = await client.get("/userinfo", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert info.status_code == 200 and "id_token" in tokens


# --- 8. Refresh tokens survive losing Redis ---


@pytest.mark.asyncio
async def test_refresh_works_from_postgres_when_redis_lost_it(client, db_session, redis_client):
    from app.oidc.refresh import issue_refresh_token

    await _setup(db_session)
    user = await create_user(db_session, email="bo@example.com", client_id="shop")
    token = await issue_refresh_token(db_session, redis_client, str(user.id), "shop", RESOURCE, auth_time=int(time.time()))
    await redis_client.flushall()

    refresh = lambda t: client.post("/token", data={"grant_type": "refresh_token", "refresh_token": t, "client_id": "shop"})  # noqa: E731
    first = await refresh(token)
    assert first.status_code == 200
    assert (await refresh(first.json()["refresh_token"])).status_code == 200  # the new one works too


# --- 9. Signing keys rotate and old ones retire ---


def test_signing_keys_rotate_and_retire(tmp_path):
    from app.oidc.keys import KeyManager

    keys = KeyManager(str(tmp_path))
    first = keys.current_kid()
    assert keys.rotate_if_due(max_age_seconds=10**6, retire_after_seconds=3600) is None

    second = keys.rotate_if_due(max_age_seconds=0.0001, retire_after_seconds=3600)
    assert second and second != first
    assert {k["kid"] for k in keys.jwks()["keys"]} == {first, second}  # old one still verifies

    keys.rotate_if_due(max_age_seconds=0, retire_after_seconds=0)  # 0 age = no rotation
    assert {k["kid"] for k in keys.jwks()["keys"]} == {second}
