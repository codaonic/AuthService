from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select

from app.db.models import Client
from tests.helpers import create_resource, create_user, extract_hidden_value, make_pkce_pair

CLIENT_URL = "https://client.example.com/oauth-client.json"
REDIRECT_URI = "https://client.example.com/callback"
RESOURCE = "https://api.example.com"


def _fake_httpx_client(doc, call_counter):
    """Stands in for the document fetch."""

    async def fetch(url):
        call_counter["n"] += 1
        assert url == CLIENT_URL
        return doc

    return fetch


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch):
    # Tests use example.com hosts; skip resolving them (the SSRF checks are
    # tested on their own below).
    from app.config import get_settings

    monkeypatch.setenv("CIMD_ALLOW_PRIVATE_HOSTS", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _valid_doc(**overrides):
    doc = {
        "client_id": CLIENT_URL,
        "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "scope": "profile email",
    }
    doc.update(overrides)
    return doc


@pytest.mark.asyncio
async def test_cimd_client_resolves_and_registers_on_first_use(client, db_session, monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr("app.oidc.cimd._fetch_document", _fake_httpx_client(_valid_doc(), calls))
    await create_resource(db_session, resource_id=RESOURCE)

    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": CLIENT_URL,
            "redirect_uri": REDIRECT_URI,
            "resource": RESOURCE,
            "code_challenge": "abc",
            "code_challenge_method": "S256",
        },
    )
    assert resp.status_code == 200, resp.text
    assert calls["n"] == 1

    result = await db_session.execute(select(Client).where(Client.client_id == CLIENT_URL))
    saved = result.scalar_one()
    assert saved.registration_method == "cimd"
    assert saved.client_type == "public"
    assert saved.redirect_uris == [REDIRECT_URI]


@pytest.mark.asyncio
async def test_cimd_rejects_document_whose_client_id_does_not_match_url(client, db_session, monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr(
        "app.oidc.cimd._fetch_document",
        _fake_httpx_client(_valid_doc(client_id="https://someone-else.example.com/doc.json"), calls),
    )
    await create_resource(db_session, resource_id=RESOURCE)

    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": CLIENT_URL,
            "redirect_uri": REDIRECT_URI,
            "resource": RESOURCE,
            "code_challenge": "abc",
            "code_challenge_method": "S256",
        },
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_cimd_client_is_cached_and_not_refetched_within_ttl(client, db_session, monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr("app.oidc.cimd._fetch_document", _fake_httpx_client(_valid_doc(), calls))
    await create_resource(db_session, resource_id=RESOURCE)

    params = {
        "response_type": "code",
        "client_id": CLIENT_URL,
        "redirect_uri": REDIRECT_URI,
        "resource": RESOURCE,
        "code_challenge": "abc",
        "code_challenge_method": "S256",
    }
    r1 = await client.get("/authorize", params=params)
    r2 = await client.get("/authorize", params=params)
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert calls["n"] == 1  # second call served from cache, no refetch


@pytest.mark.asyncio
async def test_cimd_full_flow_issues_a_token(client, db_session, monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr("app.oidc.cimd._fetch_document", _fake_httpx_client(_valid_doc(), calls))
    await create_resource(db_session, resource_id=RESOURCE)

    verifier, challenge = make_pkce_pair()
    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": CLIENT_URL,
            "redirect_uri": REDIRECT_URI,
            "resource": RESOURCE,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
        },
    )
    flow_id = extract_hidden_value(resp.text, "flow_id")
    # A CIMD client is in no login group, so only an account made through it
    # can sign in to it -- and it exists only once /authorize resolved it.
    await create_user(db_session, email="alice@example.com", password="pw-12345!", client_id=CLIENT_URL)

    login_resp = await client.post(
        "/login", data={"flow_id": flow_id, "email": "alice@example.com", "password": "pw-12345!"}
    )
    assert login_resp.status_code == 200

    consent_resp = await client.post("/consent", data={"flow_id": flow_id, "approve": "true"})
    assert consent_resp.status_code == 303
    code = parse_qs(urlparse(consent_resp.headers["location"]).query)["code"][0]

    token_resp = await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_URL,
        },
    )
    assert token_resp.status_code == 200, token_resp.text
    assert "access_token" in token_resp.json()


@pytest.mark.asyncio
async def test_cimd_client_rejects_a_client_secret(client, db_session, monkeypatch):
    """CIMD clients are always public -- sending a secret should be rejected,
    not silently accepted."""
    calls = {"n": 0}
    monkeypatch.setattr("app.oidc.cimd._fetch_document", _fake_httpx_client(_valid_doc(), calls))
    await create_resource(db_session, resource_id=RESOURCE)

    resp = await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": "bogus",
            "code_verifier": "abc",
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_URL,
            "client_secret": "should-not-be-accepted",
        },
    )
    assert resp.status_code == 401


# --- SSRF protection ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/client.json",
        "https://10.0.0.5/client.json",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/client.json",
    ],
)
async def test_cimd_refuses_internal_hosts(url, monkeypatch):
    from fastapi import HTTPException

    from app.config import get_settings
    from app.oidc.cimd import _check_fetchable

    monkeypatch.setenv("CIMD_ALLOW_PRIVATE_HOSTS", "false")
    get_settings.cache_clear()
    with pytest.raises(HTTPException):
        await _check_fetchable(url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    ["http://client.example.com/c.json", "https://client.example.com", "https://client.example.com:8443/c.json", "https://u:p@client.example.com/c.json"],
)
async def test_cimd_refuses_malformed_client_ids(url):
    from fastapi import HTTPException

    from app.oidc.cimd import _check_fetchable

    with pytest.raises(HTTPException):
        await _check_fetchable(url)


@pytest.mark.asyncio
async def test_cimd_document_size_is_capped(monkeypatch):
    import functools

    from app.oidc import cimd

    big = httpx.MockTransport(lambda r: httpx.Response(200, content=b"{" + b" " * (cimd.MAX_DOCUMENT_BYTES + 10) + b"}"))
    monkeypatch.setattr(cimd, "_transport", lambda: big)
    with pytest.raises(ValueError):
        await cimd._fetch_document(CLIENT_URL)


@pytest.mark.asyncio
async def test_cimd_does_not_follow_redirects(monkeypatch):
    import functools

    from app.oidc import cimd

    moved = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "https://10.0.0.5/x"}))
    monkeypatch.setattr(cimd, "_transport", lambda: moved)
    with pytest.raises(httpx.HTTPError):
        await cimd._fetch_document(CLIENT_URL)


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect_uris", [["javascript:alert(1)"], "https://client.example.com/callback"])
async def test_cimd_refuses_a_document_with_bad_redirect_uris(client, db_session, monkeypatch, redirect_uris):
    """A javascript: URI, or a bare string that `in` would substring-match."""
    calls = {"n": 0}
    monkeypatch.setattr("app.oidc.cimd._fetch_document", _fake_httpx_client(_valid_doc(redirect_uris=redirect_uris), calls))
    await create_resource(db_session, resource_id=RESOURCE)

    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": CLIENT_URL,
            "redirect_uri": "https://client.example.com/c",
            "resource": RESOURCE,
            "code_challenge": "abc",
            "code_challenge_method": "S256",
        },
    )
    assert resp.status_code == 400
    assert (await db_session.execute(select(Client).where(Client.client_id == CLIENT_URL))).scalar_one_or_none() is None
