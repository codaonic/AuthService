"""What may be registered as a redirect URI, wherever one is saved."""

import pytest
from sqlalchemy import select

from app.db.models import Client
from app.oidc.redirect_uris import MAX_URIS, redirect_uri_problem, validated_redirect_uris
from tests.helpers import create_admin, create_client


@pytest.mark.parametrize(
    "uri",
    [
        "https://app.example.com/callback",
        "https://app.example.com:8443/cb?x=1",
        "http://localhost:3000/cb",
        "http://127.0.0.1:8080/cb",
        "http://[::1]:8080/cb",
        "http://dev.localhost/cb",
        "com.example.app:/oauth2redirect",
        "cursor://anysphere.cursor-retrieval/oauth/callback",
    ],
)
def test_allowed(uri):
    assert redirect_uri_problem(uri) is None


@pytest.mark.parametrize(
    "uri, says",
    [
        ("javascript:alert(1)", "javascript:"),
        ("JavaScript:alert(1)", "javascript:"),
        ("data:text/html,hi", "data:"),
        ("file:///etc/passwd", "file:"),
        ("vbscript:msgbox", "vbscript:"),
        ("https://app.example.com/cb#frag", "#fragment"),
        ("http://app.example.com/cb", "https"),
        ("http://192.168.1.5/cb", "https"),
        ("https://user:pw@app.example.com/cb", "user name"),
        ("https://*.example.com/cb", "wildcards"),
        ("https://app.example.com/*", "wildcards"),
        ("/callback", "full URL"),
        ("app.example.com/cb", "full URL"),
        ("localhost:3000/cb", "full URL"),
        ("https://app.example.com/c b", "spaces"),
        ("https://app.example.com/cb\n", "spaces"),
        ("https://app.example.com:99999/cb", "not a valid URL"),
        ("https:///cb", "no host"),
        ("https://app.example.com/" + "a" * 2000, "at most"),
        ("", "text"),
        (42, "text"),
    ],
)
def test_refused(uri, says):
    assert says in redirect_uri_problem(uri)


def test_private_http_only_when_allowed():
    assert redirect_uri_problem("http://192.168.1.5:8082/", allow_private_http=True) is None
    assert redirect_uri_problem("http://10.0.0.7/cb", allow_private_http=True) is None
    assert "private address" in redirect_uri_problem("http://app.example.com/cb", allow_private_http=True)


def test_the_list_itself():
    with pytest.raises(ValueError, match="list"):
        validated_redirect_uris("https://app.example.com/cb")
    with pytest.raises(ValueError, match=f"At most {MAX_URIS}"):
        validated_redirect_uris([f"https://app.example.com/{i}" for i in range(MAX_URIS + 1)])


@pytest.mark.asyncio
async def test_self_registration_refuses_bad_uris(client):
    resp = await client.post(
        "/register", json={"redirect_uris": ["javascript:alert(document.cookie)"], "token_endpoint_auth_method": "none"}
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"

    resp = await client.post("/register", json={"redirect_uris": ["http://app.example.com/cb"]})
    assert resp.status_code == 400

    resp = await client.post(
        "/register", json={"redirect_uris": ["http://127.0.0.1:33418/callback"], "token_endpoint_auth_method": "none"}
    )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_admin_console_refuses_bad_uris(client, db_session):
    await create_admin(db_session)
    await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})

    resp = await client.post(
        "/admin/api/clients",
        json={"client_id": "shop", "client_type": "public", "user_pool": "shop", "redirect_uris": "https://shop.example.com/cb\njavascript:alert(1)"},
    )
    assert resp.status_code == 400 and "javascript:" in resp.json()["detail"]

    resp = await client.post(
        "/admin/api/clients",
        json={"client_id": "shop", "client_type": "public", "user_pool": "shop", "redirect_uris": "https://shop.example.com/cb"},
    )
    assert resp.status_code == 201

    resp = await client.patch(
        "/admin/api/clients/shop",
        json={"redirect_uris": "https://shop.example.com/cb", "post_logout_redirect_uris": "https://shop.example.com/#bye"},
    )
    assert resp.status_code == 400 and "#fragment" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_a_dangerous_uri_saved_earlier_is_never_used(client, db_session):
    await create_client(db_session, client_id="old", redirect_uris=("javascript:alert(1)",))
    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": "old",
            "redirect_uri": "javascript:alert(1)",
            "code_challenge": "abc",
            "code_challenge_method": "S256",
        },
    )
    assert resp.status_code == 400
    stored = (await db_session.execute(select(Client).where(Client.client_id == "old"))).scalar_one()
    assert stored.redirect_uris == ["javascript:alert(1)"]  # left alone, just not used
