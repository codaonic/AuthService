"""Every application belongs to a group; the group comes first and holds
its applications."""

import pytest
from sqlalchemy import select

from app.db.models import Client, UserPool
from tests.helpers import create_admin, create_client


async def _admin(client, db_session):
    await create_admin(db_session)
    await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})


def _app(client_id, group):
    return {
        "client_id": client_id,
        "client_type": "public",
        "redirect_uris": "https://app.example.com/cb",
        "user_pool": group,
    }


@pytest.mark.asyncio
async def test_an_application_cannot_be_added_without_a_group(client, db_session):
    await _admin(client, db_session)
    resp = await client.post("/admin/api/clients", json=_app("web", "  "))
    assert resp.status_code == 400 and "group" in resp.json()["detail"]
    assert (await db_session.execute(select(Client).where(Client.client_id == "web"))).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_web_and_mobile_in_one_group_share_it(client, db_session):
    await _admin(client, db_session)
    for app_id in ("myapp-web", "myapp-mobile"):
        assert (await client.post("/admin/api/clients", json=_app(app_id, "MyApp"))).status_code == 201
    apps = (await client.get("/admin/api/clients")).json()
    assert {a["client_id"]: a["pool_name"] for a in apps} == {"myapp-web": "MyApp", "myapp-mobile": "MyApp"}


@pytest.mark.asyncio
async def test_a_group_with_applications_cannot_be_deleted(client, db_session):
    await _admin(client, db_session)
    await client.post("/admin/api/clients", json=_app("web", "MyApp"))
    resp = await client.delete("/admin/api/pools/MyApp")
    assert resp.status_code == 409 and "Move them" in resp.json()["detail"]

    await client.post("/admin/api/pools", json={"name": "Empty"})
    assert (await client.delete("/admin/api/pools/Empty")).status_code == 204


@pytest.mark.asyncio
async def test_an_application_is_moved_between_groups_never_taken_out(client, db_session):
    await _admin(client, db_session)
    await client.post("/admin/api/clients", json=_app("web", "Old"))
    await client.post("/admin/api/pools", json={"name": "New"})

    resp = await client.post("/admin/api/pools/Old/remove-client", json={"client_id": "web"})
    assert resp.status_code == 400

    resp = await client.post("/admin/api/pools/New/assign-client", json={"client_id": "web"})
    assert resp.status_code == 200
    [app] = (await client.get("/admin/api/clients")).json()
    assert app["pool_name"] == "New"


@pytest.mark.asyncio
async def test_removing_the_last_application_keeps_the_group(client, db_session):
    await _admin(client, db_session)
    await client.post("/admin/api/clients", json=_app("web", "MyApp"))
    assert (await client.delete("/admin/api/clients/web")).status_code in (200, 204)
    group = (await db_session.execute(select(UserPool).where(UserPool.name == "MyApp"))).scalar_one_or_none()
    assert group is not None
