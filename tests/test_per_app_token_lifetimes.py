"""An application's own, shorter, access-token and refresh-token lifetimes."""

import base64
import hashlib
import json
import time
from datetime import timezone

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db.models import Client, RefreshToken
from app.oidc.tokens import app_ttl
from tests.helpers import create_admin, create_client, make_pkce_pair
from tests.test_flow import REDIRECT_URI, _run_authorize_to_code


def test_app_ttl_only_ever_shortens():
    assert app_ttl(0, 600) == 600
    assert app_ttl(None, 600) == 600
    assert app_ttl(120, 600) == 120
    assert app_ttl(3600, 600) == 600  # the server's was lowered since


async def _tokens(client, db_session, access=0, refresh=0):
    verifier, challenge = make_pkce_pair()
    code = await _run_authorize_to_code(client, db_session, verifier, challenge)
    app = (await db_session.execute(select(Client).where(Client.client_id == "test-client"))).scalar_one()
    app.access_token_ttl_seconds, app.refresh_token_ttl_seconds = access, refresh
    await db_session.commit()
    resp = await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": "test-client",
            "redirect_uri": REDIRECT_URI,
        },
    )
    assert resp.status_code == 200
    return resp.json()


def _claims(token: str) -> dict:
    # Only the lifetime is under test here; signatures are checked elsewhere.
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


async def _refresh_row(db_session, refresh_token):
    digest = hashlib.sha256(refresh_token.encode()).hexdigest()
    return (await db_session.execute(select(RefreshToken).where(RefreshToken.token_hash == digest))).scalar_one()


@pytest.mark.asyncio
async def test_apps_use_the_server_lifetimes_by_default(client, db_session):
    body = await _tokens(client, db_session)
    assert body["expires_in"] == get_settings().access_token_ttl_seconds


@pytest.mark.asyncio
async def test_an_app_can_shorten_its_tokens(client, db_session):
    body = await _tokens(client, db_session, access=120, refresh=3600)
    assert body["expires_in"] == 120
    claims = _claims(body["access_token"])
    assert claims["exp"] - claims["iat"] == 120

    row = await _refresh_row(db_session, body["refresh_token"])
    expires = (row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)).timestamp()
    assert abs(expires - (time.time() + 3600)) < 30

    # A rotated refresh token gets the app's lifetime again (an idle timeout).
    resp = await client.post(
        "/token", data={"grant_type": "refresh_token", "refresh_token": body["refresh_token"], "client_id": "test-client"}
    )
    assert resp.status_code == 200 and resp.json()["expires_in"] == 120


@pytest.mark.asyncio
async def test_console_only_accepts_shorter_lifetimes(client, db_session):
    await create_admin(db_session)
    await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    await create_client(db_session, client_id="shop")
    settings = get_settings()

    edit = lambda **kw: client.patch("/admin/api/clients/shop", json={"redirect_uris": "https://client.example.com/callback", **kw})  # noqa: E731

    resp = await edit(access_token_ttl_seconds=300, refresh_token_ttl_seconds=86400)
    assert resp.status_code == 200
    assert resp.json()["access_token_ttl_seconds"] == 300
    assert resp.json()["refresh_token_ttl_seconds"] == 86400
    assert resp.json()["server_access_token_ttl_seconds"] == settings.access_token_ttl_seconds

    for kw in (
        {"access_token_ttl_seconds": settings.access_token_ttl_seconds + 1},
        {"access_token_ttl_seconds": 30},
        {"refresh_token_ttl_seconds": settings.refresh_token_ttl_seconds + 1},
        {"refresh_token_ttl_seconds": 60},
    ):
        assert (await edit(**kw)).status_code == 400, kw

    resp = await edit(access_token_ttl_seconds=0, refresh_token_ttl_seconds=0)
    assert resp.json()["access_token_ttl_seconds"] == 0

    # Leaving them out of an edit keeps them.
    await edit(access_token_ttl_seconds=300)
    assert (await edit()).json()["access_token_ttl_seconds"] == 300
