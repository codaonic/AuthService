"""Applications that require two-step sign-in."""

import re
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest
from sqlalchemy import select

from app.db.models import Client, User
from tests.helpers import create_admin, create_client, create_user, extract_hidden_value

REDIRECT_URI = "https://client.example.com/callback"
PASSWORD = "bo-password-12"


async def _app(db_session, client_id="shop", require=True):
    await create_client(db_session, client_id=client_id, redirect_uris=(REDIRECT_URI,))
    client = (await db_session.execute(select(Client).where(Client.client_id == client_id))).scalar_one()
    client.require_mfa = require
    await db_session.commit()


async def _authorize(client, client_id="shop", **extra):
    return await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": "abc",
            "code_challenge_method": "S256",
            **extra,
        },
    )


async def _login(client, client_id="shop", **extra):
    flow_id = extract_hidden_value((await _authorize(client, client_id)).text, "flow_id")
    resp = await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD, **extra})
    return flow_id, resp


def _shown_secret(html: str) -> str:
    return re.search(r"Enter this key: <code>([A-Z2-7]+)</code>", html).group(1)


@pytest.mark.asyncio
async def test_login_without_two_step_is_walked_through_setup(client, db_session):
    await _app(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")

    flow_id, resp = await _login(client)
    assert resp.status_code == 200
    assert "Set up two-step sign-in" in resp.text
    secret = _shown_secret(resp.text)
    continue_secret = extract_hidden_value(resp.text, "continue_secret")

    resp = await client.post("/mfa-setup", data={"flow_id": flow_id, "continue_secret": continue_secret, "code": "000000"})
    assert resp.status_code == 400
    assert "That code didn&#39;t match" in resp.text

    code = pyotp.TOTP(secret).now()
    resp = await client.post("/mfa-setup", data={"flow_id": flow_id, "continue_secret": continue_secret, "code": code})
    assert resp.status_code == 200
    assert "Save these recovery codes" in resp.text

    user = (await db_session.execute(select(User).where(User.email == "bo@example.com"))).scalar_one()
    await db_session.refresh(user)
    assert user.mfa_secret == secret and len(user.mfa_recovery_codes) == 10

    resp = await client.post("/mfa-setup/continue", data={"flow_id": flow_id, "continue_secret": continue_secret})
    assert "is requesting access" in resp.text


@pytest.mark.asyncio
async def test_people_who_already_have_two_step_just_enter_their_code(client, db_session):
    await _app(db_session)
    user = await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    user.mfa_secret = pyotp.random_base32()
    await db_session.commit()

    _, resp = await _login(client)
    assert "Set up two-step sign-in" not in resp.text
    _, resp = await _login(client, totp_code=pyotp.TOTP(user.mfa_secret).now())
    assert "is requesting access" in resp.text


@pytest.mark.asyncio
async def test_a_session_alone_cannot_set_up_two_step(client, db_session):
    """Signed in to a sibling app with only a password: coming to the app
    that requires two-step asks for the password again before showing any
    setup, so a stolen session can't attach the thief's authenticator."""
    await _app(db_session, client_id="blog", require=False)
    await _app(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")

    _, resp = await _login(client, client_id="blog")
    assert "is requesting access" in resp.text

    resp = await _authorize(client)
    assert resp.status_code == 401
    assert "Sign in again to set it up" in resp.text
    assert "Enter this key" not in resp.text

    flow_id = extract_hidden_value(resp.text, "flow_id")
    resp = await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD})
    assert "Enter this key" in resp.text


@pytest.mark.asyncio
async def test_silent_sign_in_is_refused_until_set_up(client, db_session):
    await _app(db_session, client_id="blog", require=False)
    await _app(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    await _login(client, client_id="blog")

    resp = await _authorize(client, prompt="none")
    assert resp.status_code == 303
    assert parse_qs(urlparse(resp.headers["location"]).query)["error"] == ["interaction_required"]


@pytest.mark.asyncio
async def test_setup_needs_the_secret_shown_to_this_browser(client, db_session):
    await _app(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    flow_id, resp = await _login(client)
    secret = _shown_secret(resp.text)

    for path, data in (
        ("/mfa-setup", {"code": pyotp.TOTP(secret).now()}),
        ("/mfa-setup/continue", {}),
    ):
        resp = await client.post(path, data={"flow_id": flow_id, "continue_secret": "guess", **data})
        assert resp.status_code == 400

    user = (await db_session.execute(select(User).where(User.email == "bo@example.com"))).scalar_one()
    await db_session.refresh(user)
    assert user.mfa_secret is None


@pytest.mark.asyncio
async def test_continue_before_setup_goes_back_to_setup(client, db_session):
    await _app(db_session)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    flow_id, resp = await _login(client)
    continue_secret = extract_hidden_value(resp.text, "continue_secret")

    resp = await client.post("/mfa-setup/continue", data={"flow_id": flow_id, "continue_secret": continue_secret})
    assert "Enter this key" in resp.text
    assert "is requesting access" not in resp.text


@pytest.mark.asyncio
async def test_apps_that_do_not_require_it_let_people_straight_in(client, db_session):
    await _app(db_session, require=False)
    await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="shop")
    _, resp = await _login(client)
    assert "is requesting access" in resp.text


@pytest.mark.asyncio
async def test_admin_can_turn_it_on_and_off(client, db_session):
    await create_admin(db_session)
    await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    await _app(db_session, require=False)

    resp = await client.post("/admin/api/clients/shop/toggle-require-mfa")
    assert resp.status_code == 200 and resp.json()["require_mfa"] is True
    resp = await client.post("/admin/api/clients/shop/toggle-require-mfa")
    assert resp.json()["require_mfa"] is False
