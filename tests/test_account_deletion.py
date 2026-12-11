"""People deleting their own account, in the app (signed in) or from the
web page (email link), as Google Play and the App Store require."""

import pytest
from sqlalchemy import select

from app.db.models import User
from app.oidc import account_delete
from tests.helpers import create_client, create_user, extract_hidden_value

REDIRECT_URI = "https://client.example.com/callback"
PASSWORD = "bo-password-12"


@pytest.fixture
def told(monkeypatch):
    """The applications told (back-channel) that an account is gone."""
    calls = []

    async def notify(db, user_id, client_ids, sid=None):
        calls.append((user_id, set(client_ids)))

    from app.oidc import backchannel

    monkeypatch.setattr(backchannel, "notify", notify)
    return calls


@pytest.fixture
def mailed(monkeypatch):
    tokens = []

    async def send(redis, to, token):
        tokens.append((to, token))
        return True

    monkeypatch.setattr(account_delete, "send_account_deletion_email", send)
    return tokens


async def _setup(db_session):
    await create_client(db_session, client_id="myapp-web", redirect_uris=(REDIRECT_URI,), pool_name="MyApp")
    await create_client(db_session, client_id="myapp-mobile", redirect_uris=(REDIRECT_URI,), pool_name="MyApp")
    return await create_user(db_session, email="bo@example.com", password=PASSWORD, client_id="myapp-web")


async def _sign_in(client):
    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": "myapp-mobile",
            "redirect_uri": REDIRECT_URI,
            "code_challenge": "abc",
            "code_challenge_method": "S256",
        },
    )
    flow_id = extract_hidden_value(resp.text, "flow_id")
    await client.post("/login", data={"flow_id": flow_id, "email": "bo@example.com", "password": PASSWORD})


async def _exists(db_session, email="bo@example.com"):
    db_session.expire_all()
    return (await db_session.execute(select(User).where(User.email == email))).scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_signed_in_person_deletes_their_account_with_their_password(client, db_session, told):
    user = await _setup(db_session)
    user_id = str(user.id)
    await _sign_in(client)

    page = await client.get("/account/delete")
    assert "bo@example.com" in page.text and "myapp-mobile" in page.text and "myapp-web" in page.text

    resp = await client.post("/account/delete", data={"password": PASSWORD, "confirm": "yes"})
    assert resp.status_code == 200 and "Account deleted" in resp.text
    assert not await _exists(db_session)
    # Every application in the group is told, with the person's sub.
    assert told == [(user_id, {"myapp-web", "myapp-mobile"})]
    # The session is gone too.
    assert "Signed in as" not in (await client.get("/account")).text


@pytest.mark.asyncio
async def test_a_session_alone_is_not_enough(client, db_session, told):
    await _setup(db_session)
    await _sign_in(client)

    resp = await client.post("/account/delete", data={"password": "wrong-password", "confirm": "yes"})
    assert resp.status_code == 400 and "incorrect" in resp.text
    resp = await client.post("/account/delete", data={"password": PASSWORD})
    assert resp.status_code == 400 and "Tick the box" in resp.text
    assert await _exists(db_session) and told == []


@pytest.mark.asyncio
async def test_deleting_from_the_web_page_by_email_link(client, db_session, told, mailed):
    await _setup(db_session)

    assert "Send confirmation link" in (await client.get("/account/delete")).text
    resp = await client.post("/account/delete/request", data={"email": "Bo@Example.com"})
    assert "If an account with that email exists" in resp.text
    [(to, token)] = mailed
    assert to == "bo@example.com"

    page = await client.get("/account/delete/confirm", params={"token": token})
    assert page.status_code == 200 and "myapp-web" in page.text
    assert await _exists(db_session)  # looking doesn't delete

    resp = await client.post("/account/delete/confirm", data={"token": token, "confirm": "yes"})
    assert "Account deleted" in resp.text
    assert not await _exists(db_session) and len(told) == 1

    # Single use.
    again = await client.post("/account/delete/confirm", data={"token": token, "confirm": "yes"})
    assert again.status_code == 400


@pytest.mark.asyncio
async def test_the_web_page_never_says_whether_an_account_exists(client, db_session, mailed):
    await _setup(db_session)
    known = await client.post("/account/delete/request", data={"email": "bo@example.com"})
    unknown = await client.post("/account/delete/request", data={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 200
    assert "If an account with that email exists" in unknown.text
    assert [to for to, _ in mailed] == ["bo@example.com"]


@pytest.mark.asyncio
async def test_a_link_stops_working_once_the_email_changes(client, db_session, mailed):
    user = await _setup(db_session)
    await client.post("/account/delete/request", data={"email": "bo@example.com"})
    [(_, token)] = mailed
    user.email = "bo.new@example.com"
    await db_session.commit()

    assert (await client.get("/account/delete/confirm", params={"token": token})).status_code == 400
    resp = await client.post("/account/delete/confirm", data={"token": token, "confirm": "yes"})
    assert resp.status_code == 400
    assert await _exists(db_session, "bo.new@example.com")


@pytest.mark.asyncio
async def test_a_bad_link_is_refused(client):
    assert (await client.get("/account/delete/confirm", params={"token": "made-up"})).status_code == 400
