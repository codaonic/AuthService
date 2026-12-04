"""Refused /token requests are logged with why, while the response stays the
bare OAuth error."""

import json
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.db.models import Client
from tests.helpers import create_client, create_user, extract_hidden_value, make_pkce_pair

REDIRECT_URI = "https://client.example.com/callback"


def _refusals(caplog) -> list[dict]:
    events = []
    for record in caplog.records:
        try:
            event = json.loads(record.getMessage())
        except ValueError:
            continue
        if event.get("event") == "token_refused":
            events.append(event)
    return events


async def _code(client, db_session, grants=("authorization_code", "refresh_token")):
    await create_client(db_session, client_id="shop", redirect_uris=(REDIRECT_URI,), grant_types=grants)
    await create_user(db_session, email="bo@example.com", password="bo-password-12", client_id="shop")
    verifier, challenge = make_pkce_pair()
    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": "shop",
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    flow_id = extract_hidden_value(resp.text, "flow_id")
    await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": "bo-password-12"})
    resp = await client.post("/consent", data={"flow_id": flow_id, "approve": "true"})
    return parse_qs(urlparse(resp.headers["location"]).query)["code"][0], verifier


def _exchange(code, verifier):
    return {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "client_id": "shop",
        "redirect_uri": REDIRECT_URI,
    }


@pytest.mark.asyncio
async def test_a_code_redeemed_twice_is_logged(client, db_session, caplog):
    code, verifier = await _code(client, db_session)
    assert (await client.post("/token", data=_exchange(code, verifier))).status_code == 200

    caplog.clear()
    resp = await client.post("/token", data=_exchange(code, verifier))
    assert resp.status_code == 400
    assert resp.json()["detail"] == "invalid_grant"  # nothing more for the caller

    [event] = _refusals(caplog)
    assert event["client_id"] == "shop" and event["grant_type"] == "authorization_code"
    assert event["error"] == "invalid_grant" and "already used" in event["reason"]


@pytest.mark.asyncio
async def test_a_reused_refresh_token_is_logged(client, db_session, caplog):
    code, verifier = await _code(client, db_session)
    tokens = (await client.post("/token", data=_exchange(code, verifier))).json()
    refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": "shop"}
    assert (await client.post("/token", data=refresh)).status_code == 200

    caplog.clear()
    assert (await client.post("/token", data=refresh)).status_code == 400
    [event] = _refusals(caplog)
    assert event["grant_type"] == "refresh_token" and "already used" in event["reason"]


@pytest.mark.asyncio
async def test_an_app_not_allowed_to_refresh_is_logged(client, db_session, caplog):
    code, verifier = await _code(client, db_session)
    tokens = (await client.post("/token", data=_exchange(code, verifier))).json()
    app = (await db_session.execute(select(Client).where(Client.client_id == "shop"))).scalar_one()
    app.grant_types = ["authorization_code"]
    await db_session.commit()

    caplog.clear()
    resp = await client.post(
        "/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": "shop"}
    )
    assert resp.status_code == 400 and resp.json()["error"] == "unauthorized_client"
    [event] = _refusals(caplog)
    assert event["error"] == "unauthorized_client" and "grant_type" in event["reason"]


@pytest.mark.asyncio
async def test_a_wrong_secret_is_logged_too(client, db_session, caplog):
    await create_client(
        db_session, client_id="svc", client_type="confidential", grant_types=("client_credentials",), client_secret="right"
    )
    caplog.clear()
    resp = await client.post(
        "/token",
        data={"grant_type": "client_credentials", "client_id": "svc", "client_secret": "wrong", "resource": "https://api.example.com"},
    )
    assert resp.status_code == 401
    [event] = _refusals(caplog)
    assert event["client_id"] == "svc" and event["error"] == "invalid_client"
    assert "wrong" not in json.dumps(event)  # never the secret itself
