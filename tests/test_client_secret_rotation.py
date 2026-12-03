"""Replacing an application's client secret without an outage."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.db.models import Client
from tests.helpers import create_admin, create_client

RESOURCE = "https://api.example.com"


async def _setup(client, db_session):
    await create_admin(db_session)
    await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    await create_client(
        db_session, client_id="svc", client_type="confidential", grant_types=("client_credentials",), client_secret="old-secret"
    )


async def _token(client, secret):
    resp = await client.post(
        "/token",
        data={"grant_type": "client_credentials", "client_id": "svc", "client_secret": secret, "resource": RESOURCE},
    )
    return resp.status_code


@pytest.mark.asyncio
async def test_old_secret_keeps_working_during_the_overlap(client, db_session):
    await _setup(client, db_session)
    resp = await client.post("/admin/api/clients/svc/rotate-secret", json={"keep_old_hours": 24})
    assert resp.status_code == 200
    body = resp.json()
    new_secret = body["client_secret"]
    assert new_secret and new_secret != "old-secret"
    assert body["previous_secret_expires_at"] is not None

    assert await _token(client, new_secret) == 200
    assert await _token(client, "old-secret") == 200
    assert await _token(client, "made-up") == 401


@pytest.mark.asyncio
async def test_old_secret_stops_when_the_overlap_ends(client, db_session):
    await _setup(client, db_session)
    new_secret = (await client.post("/admin/api/clients/svc/rotate-secret", json={"keep_old_hours": 24})).json()["client_secret"]

    stored = (await db_session.execute(select(Client).where(Client.client_id == "svc"))).scalar_one()
    stored.previous_secret_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.commit()

    assert await _token(client, "old-secret") == 401
    assert await _token(client, new_secret) == 200
    assert (await client.get("/admin/api/clients")).json()[0]["previous_secret_expires_at"] is None


@pytest.mark.asyncio
async def test_a_leaked_secret_can_stop_at_once(client, db_session):
    await _setup(client, db_session)
    new_secret = (await client.post("/admin/api/clients/svc/rotate-secret", json={"keep_old_hours": 0})).json()["client_secret"]
    assert await _token(client, "old-secret") == 401
    assert await _token(client, new_secret) == 200


@pytest.mark.asyncio
async def test_admin_can_end_the_overlap_early(client, db_session):
    await _setup(client, db_session)
    await client.post("/admin/api/clients/svc/rotate-secret", json={"keep_old_hours": 24})
    resp = await client.post("/admin/api/clients/svc/end-previous-secret")
    assert resp.json()["previous_secret_expires_at"] is None
    assert await _token(client, "old-secret") == 401


@pytest.mark.asyncio
async def test_rotating_twice_leaves_only_one_old_secret(client, db_session):
    await _setup(client, db_session)
    second = (await client.post("/admin/api/clients/svc/rotate-secret", json={"keep_old_hours": 24})).json()["client_secret"]
    third = (await client.post("/admin/api/clients/svc/rotate-secret", json={"keep_old_hours": 24})).json()["client_secret"]
    assert await _token(client, "old-secret") == 401
    assert await _token(client, second) == 200
    assert await _token(client, third) == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [-1, 7 * 24 + 1])
async def test_overlap_is_bounded(client, db_session, hours):
    await _setup(client, db_session)
    resp = await client.post("/admin/api/clients/svc/rotate-secret", json={"keep_old_hours": hours})
    assert resp.status_code == 400
    assert await _token(client, "old-secret") == 200


@pytest.mark.asyncio
async def test_apps_without_a_secret_have_none_to_rotate(client, db_session):
    await _setup(client, db_session)
    await create_client(db_session, client_id="spa", client_type="public")
    resp = await client.post("/admin/api/clients/spa/rotate-secret", json={})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_rotation_needs_an_admin(client, db_session):
    await create_client(
        db_session, client_id="svc", client_type="confidential", grant_types=("client_credentials",), client_secret="old-secret"
    )
    resp = await client.post("/admin/api/clients/svc/rotate-secret", json={})
    assert resp.status_code == 401
