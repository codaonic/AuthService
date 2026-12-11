"""Regression tests for the findings of the security audit (run-1).

Each test reproduces one confirmed finding and asserts the fixed behaviour.
"""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.auth.password_reset import create_email_verification_token, create_password_reset_token
from app.db.models import User, WebAuthnCredential
from tests.helpers import create_client, create_resource, create_user

REDIRECT_URI = "https://client.example.com/callback"
RESOURCE = "https://api.example.com"


# --- Recovery tokens are bound to the address they were sent to ------------


@pytest.mark.asyncio
async def test_reset_link_for_old_address_stops_working_after_email_change(client, db_session, redis_client):
    user = await create_user(db_session, email="old-owner@example.com", password="old-password!")
    token = await create_password_reset_token(redis_client, str(user.id), user.email)

    user.email = "new-owner@example.com"
    await db_session.commit()

    resp = await client.post(
        "/reset-password", data={"token": token, "password": "attacker-pw-1!", "confirm_password": "attacker-pw-1!"}
    )
    assert resp.status_code == 400
    await db_session.refresh(user)
    from app.auth.passwords import verify_password

    assert verify_password("old-password!", user.password_hash)


@pytest.mark.asyncio
async def test_verify_link_for_old_address_does_not_verify_new_address(client, db_session, redis_client):
    user = await create_user(db_session, email="old-owner@example.com")
    token = await create_email_verification_token(redis_client, str(user.id), user.email)

    user.email = "new-owner@example.com"
    user.email_verified = False
    await db_session.commit()

    resp = await client.get("/verify-email", params={"token": token})
    assert resp.status_code == 400
    await db_session.refresh(user)
    assert user.email_verified is False


@pytest.mark.asyncio
async def test_completed_reset_cancels_other_outstanding_reset_links(client, db_session, redis_client):
    user = await create_user(db_session, email="alice@example.com", password="old-password!")
    first = await create_password_reset_token(redis_client, str(user.id), user.email)
    second = await create_password_reset_token(redis_client, str(user.id), user.email)

    ok = await client.post(
        "/reset-password", data={"token": second, "password": "owner-pw-123!", "confirm_password": "owner-pw-123!"}
    )
    assert ok.status_code == 200
    stale = await client.post(
        "/reset-password", data={"token": first, "password": "other-pw-123!", "confirm_password": "other-pw-123!"}
    )
    assert stale.status_code == 400


@pytest.mark.asyncio
async def test_admin_email_change_cancels_links_sent_to_old_address(client, db_session, redis_client):
    from tests.helpers import create_admin

    await create_client(db_session, client_id="test-client", redirect_uris=(REDIRECT_URI,))
    user = await create_user(db_session, email="old-owner@example.com", password="old-password!")
    reset = await create_password_reset_token(redis_client, str(user.id), user.email)
    await create_admin(db_session)
    login = await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    assert login.status_code == 200

    patch = await client.patch(
        f"/admin/api/users/{user.id}",
        json={"email": "new-owner@example.com", "username": "", "first_name": "", "last_name": "", "phone": "", "client_id": ""},
    )
    assert patch.status_code == 200, patch.text
    assert not await redis_client.keys("password_reset:*")
    client.cookies.clear()
    resp = await client.post(
        "/reset-password", data={"token": reset, "password": "attacker-pw-1!", "confirm_password": "attacker-pw-1!"}
    )
    assert resp.status_code == 400


# --- Pre-account hijack -------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_of_unverified_account_removes_credentials_added_before_verification(
    client, db_session, redis_client
):
    """Someone signs up with another person's address and adds a passkey. When
    the real owner resets the password, that passkey must not survive."""
    user = await create_user(db_session, email="victim@example.com", password="attacker-pw-1")
    assert not user.email_verified
    db_session.add(WebAuthnCredential(user_id=user.id, credential_id=b"attacker-cred", public_key=b"k", sign_count=0))
    user.mfa_secret = "JBSWY3DPEHPK3PXP"
    await db_session.commit()

    token = await create_password_reset_token(redis_client, str(user.id), user.email)
    resp = await client.post(
        "/reset-password", data={"token": token, "password": "owner-pw-123!", "confirm_password": "owner-pw-123!"}
    )
    assert resp.status_code == 200
    await db_session.refresh(user)
    creds = (await db_session.execute(select(WebAuthnCredential).where(WebAuthnCredential.user_id == user.id))).all()
    assert creds == []
    assert user.mfa_secret is None
    assert user.email_verified is True


@pytest.mark.asyncio
async def test_reset_of_verified_account_keeps_its_passkeys(client, db_session, redis_client):
    user = await create_user(db_session, email="alice@example.com", password="old-password!")
    user.email_verified = True
    db_session.add(WebAuthnCredential(user_id=user.id, credential_id=b"own-cred", public_key=b"k", sign_count=0))
    await db_session.commit()

    token = await create_password_reset_token(redis_client, str(user.id), user.email)
    resp = await client.post(
        "/reset-password", data={"token": token, "password": "owner-pw-123!", "confirm_password": "owner-pw-123!"}
    )
    assert resp.status_code == 200
    creds = (await db_session.execute(select(WebAuthnCredential).where(WebAuthnCredential.user_id == user.id))).all()
    assert len(creds) == 1


# --- The email-verification wait is bound to the browser that signed in ----


@pytest.mark.asyncio
async def test_flow_id_alone_cannot_resume_a_verified_email_wait(client, db_session, monkeypatch):
    from tests.test_verified_email_gate import _app, _signup, _token
    from tests.helpers import extract_hidden_value

    links: list[str] = []

    async def fake_send(to, subject, body):
        links.extend(w for w in body.split() if "/verify-email?token=" in w)

    monkeypatch.setattr("app.email.send_email", fake_send)
    await _app(db_session)
    flow_id, waiting = await _signup(client)
    secret = extract_hidden_value(waiting.text, "continue_secret")
    await client.get("/verify-email", params={"token": _token(links[0])})

    # The person who started the flow knows flow_id but never saw the page.
    attacker = await client.post("/verify-email/continue", data={"flow_id": flow_id})
    assert attacker.status_code == 400
    wrong = await client.post("/verify-email/continue", data={"flow_id": flow_id, "continue_secret": "guess"})
    assert wrong.status_code == 400
    status = await client.get("/verify-email/status", params={"flow_id": flow_id})
    assert status.json()["expired"] is True

    # The browser that signed in still carries on.
    done = await client.post("/verify-email/continue", data={"flow_id": flow_id, "continue_secret": secret})
    assert done.status_code == 200 and "is requesting access" in done.text


# --- Cookie-authenticated POSTs only from this service's own origin --------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.test"},
        {"Origin": "https://sibling.example.com"},
        {"Origin": "null"},
        {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
        {"Origin": "null", "Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
async def test_cross_origin_login_post_is_refused(client, db_session, headers):
    """Login CSRF: another site must not be able to sign the browser in."""
    await create_user(db_session, email="attacker@example.com", password="attacker-password-1")
    from tests.test_password_reset import _get_flow_id

    flow_id = await _get_flow_id(client, db_session)
    resp = await client.post(
        "/login",
        data={"flow_id": flow_id, "email": "attacker@example.com", "password": "attacker-password-1"},
        headers=headers,
    )
    assert resp.status_code == 403
    assert "set-cookie" not in resp.headers


@pytest.mark.asyncio
async def test_same_origin_login_post_still_works(client, db_session):
    from app.config import get_settings
    from tests.test_password_reset import _get_flow_id

    await create_user(db_session, email="alice@example.com", password="alice-password-1")
    flow_id = await _get_flow_id(client, db_session)
    origin = get_settings().issuer.rstrip("/")
    resp = await client.post(
        "/login",
        data={"flow_id": flow_id, "email": "alice@example.com", "password": "alice-password-1"},
        headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"},
    )
    assert resp.status_code == 200
    assert "auth_session" in resp.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_own_form_post_with_null_origin_still_works(client, db_session):
    """Under `Referrer-Policy: no-referrer` browsers send `Origin: null` on a
    page's own form posts; the browser-set Sec-Fetch-Site still says
    same-origin, so the sign-in goes through."""
    from tests.test_password_reset import _get_flow_id

    await create_user(db_session, email="alice@example.com", password="alice-password-1")
    flow_id = await _get_flow_id(client, db_session)
    resp = await client.post(
        "/login",
        data={"flow_id": flow_id, "email": "alice@example.com", "password": "alice-password-1"},
        headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"},
    )
    assert resp.status_code == 200
    assert "auth_session" in resp.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_token_endpoint_is_not_subject_to_the_origin_check(client, db_session):
    resp = await client.post(
        "/token", data={"grant_type": "authorization_code", "client_id": "nobody"}, headers={"Origin": "https://spa.test"}
    )
    assert resp.status_code != 403 or "cross-origin" not in resp.text


# --- /account/password counts toward the login lockout ----------------------


@pytest.mark.asyncio
async def test_account_password_change_is_locked_after_repeated_wrong_guesses(client, db_session, monkeypatch):
    from app.config import get_settings
    from tests.test_account_security import PASSWORD, _signed_in

    monkeypatch.setenv("LOGIN_MAX_FAILURES", "3")
    get_settings.cache_clear()
    await _signed_in(client, db_session)
    for i in range(3):
        bad = await client.post(
            "/account/password",
            data={"current_password": f"wrong-{i}", "new_password": "attacker-pw-1", "confirm_password": "attacker-pw-1"},
        )
        assert bad.status_code == 400
    locked = await client.post(
        "/account/password",
        data={"current_password": PASSWORD, "new_password": "attacker-pw-1", "confirm_password": "attacker-pw-1"},
    )
    assert locked.status_code == 429


# --- Client authentication -----------------------------------------------------


async def _admin_logged_in(client, db_session):
    from tests.helpers import create_admin

    await create_admin(db_session)
    resp = await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_url_shaped_static_confidential_client_still_needs_its_secret(client, db_session, monkeypatch):
    """An https:// client_id must not turn a confidential client into a
    secretless CIMD one."""
    import httpx

    await create_client(
        db_session,
        client_id="https://svc.example.com/oauth/app",
        client_type="confidential",
        client_secret="the-real-secret",
        grant_types=("client_credentials",),
    )

    async def fail_fetch(url):
        raise httpx.HTTPStatusError("404", request=httpx.Request("GET", url), response=httpx.Response(404))

    monkeypatch.setattr("app.oidc.cimd._fetch_document", fail_fetch)
    no_secret = await client.post(
        "/token",
        data={"grant_type": "client_credentials", "client_id": "https://svc.example.com/oauth/app", "resource": RESOURCE},
    )
    assert no_secret.status_code == 401
    with_secret = await client.post(
        "/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "https://svc.example.com/oauth/app",
            "client_secret": "the-real-secret",
            "resource": RESOURCE,
        },
    )
    assert with_secret.status_code == 200, with_secret.text


@pytest.mark.asyncio
async def test_public_client_with_client_credentials_cannot_mint_tokens(client, db_session):
    """Even if one already exists in the database (made before this fix)."""
    await create_client(db_session, client_id="pub-svc", client_type="public", grant_types=("client_credentials",))
    resp = await client.post(
        "/token", data={"grant_type": "client_credentials", "client_id": "pub-svc", "resource": RESOURCE}
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_unknown_client_type_fails_closed(client, db_session):
    await create_client(db_session, client_id="svc-typo", client_type="Confidential", grant_types=("client_credentials",))
    resp = await client.post(
        "/token", data={"grant_type": "client_credentials", "client_id": "svc-typo", "resource": RESOURCE}
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"client_id": "pub-svc", "client_type": "public", "grant_types": ["client_credentials"]},
        {"client_id": "svc-typo", "client_type": "Confidential", "grant_types": ["client_credentials"]},
        {"client_id": "https://svc.example.com/app", "client_type": "confidential", "grant_types": ["client_credentials"]},
    ],
)
async def test_admin_create_client_validates_type_grants_and_id(client, db_session, body):
    await _admin_logged_in(client, db_session)
    resp = await client.post("/admin/api/clients", json={"redirect_uris": REDIRECT_URI, "user_pool": "default", **body})
    assert resp.status_code in (400, 422), resp.text


@pytest.mark.asyncio
async def test_admin_can_still_create_a_confidential_service_client(client, db_session):
    await _admin_logged_in(client, db_session)
    resp = await client.post(
        "/admin/api/clients",
        json={
            "client_id": "svc",
            "client_type": "confidential",
            "grant_types": ["client_credentials"],
            "application_type": "service",
            "user_pool": "default",
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["client_secret"]


# --- Admin sign-in and sessions ------------------------------------------------


def _client_from(ip):
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    return AsyncClient(transport=ASGITransport(app=app, client=(ip, 1234)), base_url="http://testserver")


@pytest.mark.asyncio
async def test_strangers_wrong_passwords_do_not_lock_the_admin_out(client, db_session):
    from tests.helpers import create_admin

    await create_admin(db_session)
    async with _client_from("203.0.113.66") as attacker:
        for _ in range(10):
            r = await attacker.post("/admin/api/login", json={"email": "admin@example.com", "password": "guess"})
            assert r.status_code in (401, 429)
    async with _client_from("198.51.100.7") as owner:
        ok = await owner.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio
async def test_unknown_admin_email_costs_the_same_argon2_work(client, db_session, monkeypatch):
    from tests.helpers import create_admin
    import app.admin.api as admin_api

    await create_admin(db_session)
    calls = {"burn": 0}
    real = admin_api.burn_password_check

    async def counting(password):
        calls["burn"] += 1
        await real(password)

    monkeypatch.setattr(admin_api, "burn_password_check", counting)
    r = await client.post("/admin/api/login", json={"email": "nobody@example.com", "password": "guess"})
    assert r.status_code == 401
    assert calls["burn"] == 1


@pytest.mark.asyncio
async def test_admin_session_expires_on_the_server_after_the_admin_lifetime(client, db_session, redis_client):
    from app.config import get_settings

    await _admin_logged_in(client, db_session)
    sid = client.cookies.get(get_settings().admin_session_cookie_name)
    assert await redis_client.ttl(f"session:{sid}") <= get_settings().admin_session_ttl_seconds


@pytest.mark.asyncio
async def test_admin_password_change_ends_the_admins_other_sessions(client, db_session):
    from app.config import get_settings
    from tests.helpers import create_admin

    await create_admin(db_session)
    name = get_settings().admin_session_cookie_name
    async with _client_from("10.0.0.1") as other:
        r = await other.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
        assert r.status_code == 200
        old_session = other.cookies.get(name)
    r = await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    assert r.status_code == 200
    changed = await client.post(
        "/admin/api/account/password",
        json={"current_password": "admin-password!", "new_password": "new-admin-pw-1", "confirm_password": "new-admin-pw-1"},
    )
    assert changed.status_code == 200, changed.text
    assert (await client.get("/admin/api/me")).status_code == 200  # this session stays
    client.cookies.clear()
    client.cookies.set(name, old_session)
    assert (await client.get("/admin/api/me")).status_code == 401


# --- Rate limits and bounded audit records -------------------------------------


@pytest.mark.asyncio
async def test_revoke_is_rate_limited_like_token(client, db_session, monkeypatch):
    from app.config import get_settings

    await create_client(db_session, client_id="conf-app", client_type="confidential", client_secret="s3cret")
    statuses = []
    for i in range(25):
        r = await client.post("/revoke", data={"token": "x", "client_id": "conf-app", "client_secret": f"wrong-{i}"})
        statuses.append(r.status_code)
    assert 429 in statuses


@pytest.mark.asyncio
async def test_audit_fields_are_bounded(client, db_session):
    from app.audit import MAX_FIELD_LENGTH, _recent_events, log_event

    log_event("test_event", email="a" * 100_000)
    assert len(_recent_events[-1]["email"]) <= MAX_FIELD_LENGTH + 1


@pytest.mark.asyncio
async def test_oversized_admin_login_email_is_rejected(client, db_session):
    r = await client.post("/admin/api/login", json={"email": "a" * 2_000_000 + "@x.test", "password": "x"})
    assert r.status_code == 422


# --- Refresh tokens: Postgres is the record -----------------------------------


async def _refresh_setup(db_session, redis_client, *, session_ttl=0, auth_time=None):
    import time as _time

    from app.oidc.refresh import issue_refresh_token

    c = await create_client(db_session, client_id="shop")
    c.session_ttl_seconds = session_ttl
    await create_resource(db_session, resource_id=RESOURCE)
    user = await create_user(db_session, email="ru@example.com", client_id="shop")
    await db_session.commit()
    token = await issue_refresh_token(
        db_session, redis_client, str(user.id), "shop", RESOURCE,
        auth_time=auth_time if auth_time is not None else round(_time.time()),
    )
    return user, token


async def _refresh(client, token):
    return await client.post("/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": "shop"})


@pytest.mark.asyncio
async def test_revocation_sticks_when_redis_has_lost_the_token(client, db_session, redis_client):
    _, token = await _refresh_setup(db_session, redis_client)
    for k in await redis_client.keys("refresh:*"):
        await redis_client.delete(k)
    assert (await client.post("/revoke", data={"token": token, "client_id": "shop"})).status_code == 200
    assert (await _refresh(client, token)).status_code == 400


@pytest.mark.asyncio
async def test_backchannel_logout_works_when_redis_has_lost_the_token(client, db_session, redis_client):
    _, token = await _refresh_setup(db_session, redis_client)
    for k in await redis_client.keys("refresh:*"):
        await redis_client.delete(k)
    out = await client.post("/logout", data={"client_id": "shop", "refresh_token": token})
    assert out.status_code < 400, out.text
    assert (await _refresh(client, token)).status_code == 400


@pytest.mark.asyncio
async def test_a_redis_copy_whose_row_was_already_claimed_is_refused(client, db_session, redis_client):
    """The race: another request claimed the Postgres row after missing Redis."""
    from datetime import datetime, timezone

    from app.db.models import RefreshToken

    _, token = await _refresh_setup(db_session, redis_client)
    row = (await db_session.execute(select(RefreshToken))).scalar_one()
    row.revoked_at = datetime.now(timezone.utc)
    await db_session.commit()
    assert await redis_client.keys("refresh:*")  # the Redis copy is still there
    assert (await _refresh(client, token)).status_code == 400


@pytest.mark.asyncio
async def test_deleting_an_app_clears_its_refresh_tokens_from_redis(client, db_session, redis_client):
    await _admin_logged_in(client, db_session)
    await create_client(db_session, client_id="web")
    from app.oidc.refresh import issue_refresh_token

    await create_client(db_session, client_id="shop")
    user = await create_user(db_session, email="ru@example.com", client_id="web")
    await issue_refresh_token(db_session, redis_client, str(user.id), "shop", RESOURCE)
    assert await redis_client.keys("refresh:*")
    assert (await client.delete("/admin/api/clients/shop")).status_code == 204
    assert not await redis_client.keys("refresh:*")


@pytest.mark.asyncio
async def test_token_without_a_sign_in_time_cannot_dodge_the_apps_timeout(client, db_session, redis_client):
    from app.oidc.refresh import issue_refresh_token

    c = await create_client(db_session, client_id="shop")
    c.session_ttl_seconds = 604800
    await create_resource(db_session, resource_id=RESOURCE)
    user = await create_user(db_session, email="ru@example.com", client_id="shop")
    await db_session.commit()
    legacy = await issue_refresh_token(db_session, redis_client, str(user.id), "shop", RESOURCE)  # no auth_time
    assert (await _refresh(client, legacy)).status_code == 400


# --- Team managers ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_expired_manager_cannot_manage(client, db_session):
    from datetime import datetime, timedelta, timezone

    from app.db.models import TeamMember
    from tests.test_oidc_upgrades import _manager_setup

    team, worker, _ = await _manager_setup(client, db_session)
    boss = (await db_session.execute(select(TeamMember).where(TeamMember.is_manager.is_(True)))).scalar_one()
    boss.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    await db_session.commit()
    assert "Team: Support" not in (await client.get("/account")).text
    resp = await client.post(f"/account/teams/{team.id}/members", data={"email": "bo@example.com"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_a_manager_cannot_see_or_remove_members_from_another_group(client, db_session):
    from app.db.models import TeamMember
    from tests.test_oidc_upgrades import _manager_setup

    team, _, outsider = await _manager_setup(client, db_session)
    db_session.add(TeamMember(team_id=team.id, user_id=outsider.id))
    await db_session.commit()
    assert "cy@example.com" not in (await client.get("/account")).text
    resp = await client.post(f"/account/teams/{team.id}/members/{outsider.id}/remove")
    assert resp.status_code == 404
    still = (await db_session.execute(select(TeamMember).where(TeamMember.user_id == outsider.id))).scalar_one_or_none()
    assert still is not None


# --- /account session list and per-app sign-out ---------------------------------


@pytest.mark.asyncio
async def test_account_page_never_shows_a_session_cookie_value(client, db_session, redis_client):
    from app.auth.sessions import create_session, session_handle
    from app.config import get_settings
    from tests.test_account_security import _signed_in

    user = await _signed_in(client, db_session)
    other = await create_session(redis_client, str(user.id))
    page = await client.get("/account")
    current = client.cookies.get(get_settings().session_cookie_name)
    assert other not in page.text and current not in page.text
    assert session_handle(other) in page.text
    # Revoking by the shown handle still works.
    await client.post(f"/account/sessions/{session_handle(other)}/revoke")
    assert not await redis_client.exists(f"session:{other}")


@pytest.mark.asyncio
async def test_a_per_app_sign_out_outlives_the_session_it_applies_to(client, db_session, redis_client):
    from app.auth.sessions import APP_LOGOUT_PREFIX, create_session, sign_in, sign_out_app
    from app.config import get_settings

    user = await create_user(db_session)
    sid = await create_session(redis_client, str(user.id))
    await sign_out_app(redis_client, str(user.id), "app-a")
    await redis_client.expire(f"{APP_LOGOUT_PREFIX}{user.id}", 10)  # nearly worn off
    await sign_in(redis_client, sid, str(user.id), "app-b")  # session slides on
    assert await redis_client.ttl(f"{APP_LOGOUT_PREFIX}{user.id}") >= get_settings().session_ttl_seconds - 5


# --- CIMD fetch is pinned to the checked address ---------------------------------


@pytest.mark.asyncio
async def test_cimd_connection_cannot_be_rebound_to_an_internal_address(monkeypatch):
    import asyncio

    import httpcore

    from app.oidc import cimd

    answers = iter([[(None, None, None, None, ("93.184.216.34", 443))]])

    async def resolver(host, port, **kw):
        return next(answers, [(None, None, None, None, ("127.0.0.1", 443))])

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    await cimd._check_fetchable("https://rebind.example/x")  # first answer: public

    connected = []

    class Spy(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host, *a, **k):
            connected.append(host)
            raise httpcore.ConnectError("blocked in test")

        async def sleep(self, s):
            pass

    backend = cimd._PinnedBackend(Spy())
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("rebind.example", 443)  # second answer: loopback
    assert connected == []  # never connected anywhere


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "::127.0.0.1"])
def test_cimd_rejects_internal_addresses_in_any_spelling(address):
    from app.oidc.cimd import _is_public

    assert not _is_public(address)
