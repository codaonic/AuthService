"""The one set of rules every new password has to meet."""

import hashlib

import httpx
import pytest

from app.auth import password_policy
from app.auth.password_policy import check_new_password, password_problem
from app.config import get_settings
from tests.helpers import create_admin, create_client, extract_hidden_value


@pytest.fixture
def default_policy(monkeypatch):
    """The real defaults (tests/conftest.py lowers the length for older tests)."""
    monkeypatch.delenv("PASSWORD_MIN_LENGTH", raising=False)
    monkeypatch.delenv("PASSWORD_BREACH_CHECK", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_default_minimum_is_12(default_policy):
    assert password_problem("eleven-char") == "Password must be at least 12 characters"
    assert password_problem("twelve-chars") is None


def test_minimum_never_goes_below_8(monkeypatch):
    monkeypatch.setenv("PASSWORD_MIN_LENGTH", "4")
    get_settings.cache_clear()
    try:
        assert password_problem("seven77") == "Password must be at least 8 characters"
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(
    "password",
    ["password1234", "Password1234", "123456789012", "qwertyuiop123", "aaaaaaaaaaaa", "abcabcabcabc", "121212121212", "abcdefghijklm", "zyxwvutsrqpo"],
)
def test_common_and_patterned_passwords_are_refused(default_policy, password):
    assert "too common" in password_problem(password)


def test_password_cannot_be_the_email(default_policy):
    assert "email" in password_problem("nia.park.example@example.com", email="Nia.Park.Example@example.com")
    assert "email" in password_problem("nia.park.example", email="nia.park.example@example.com")
    assert password_problem("nia-has-a-long-pass", email="nia@example.com") is None


def test_overlong_passwords_are_refused(default_policy):
    assert "at most" in password_problem("x" * 100 + "y" * 200)


class _FakeResponse:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def _fake_pwned(monkeypatch, *, lines=None, fail=False, seen=None):
    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def get(self, url, headers=None):
            if seen is not None:
                seen.append(url)
            if fail:
                raise httpx.ConnectError("down")
            return _FakeResponse("\r\n".join(lines or []))

    monkeypatch.setattr(password_policy.httpx, "AsyncClient", FakeClient)


@pytest.mark.asyncio
async def test_breach_check_sends_only_a_hash_prefix(default_policy, monkeypatch):
    monkeypatch.setenv("PASSWORD_BREACH_CHECK", "true")
    get_settings.cache_clear()
    password = "leaked-but-long-1"
    digest = hashlib.sha1(password.encode()).hexdigest().upper()
    seen: list[str] = []
    _fake_pwned(monkeypatch, lines=[f"{digest[5:]}:42", "0" * 35 + ":0"], seen=seen)

    assert "data breach" in await check_new_password(password)
    assert seen == [f"{password_policy.PWNED_RANGE_URL}{digest[:5]}"]
    assert password not in seen[0]


@pytest.mark.asyncio
async def test_breach_check_padding_rows_and_outages_do_not_block(default_policy, monkeypatch):
    monkeypatch.setenv("PASSWORD_BREACH_CHECK", "true")
    get_settings.cache_clear()
    password = "not-leaked-long-1"
    digest = hashlib.sha1(password.encode()).hexdigest().upper()
    _fake_pwned(monkeypatch, lines=[f"{digest[5:]}:0"])  # a padding row
    assert await check_new_password(password) is None

    _fake_pwned(monkeypatch, fail=True)
    assert await check_new_password(password) is None


@pytest.mark.asyncio
async def test_breach_check_is_off_by_default(default_policy, monkeypatch):
    seen: list[str] = []
    _fake_pwned(monkeypatch, seen=seen)
    assert await check_new_password("some-long-password") is None
    assert seen == []


@pytest.mark.asyncio
async def test_signup_uses_the_policy(client, db_session, default_policy):
    await create_client(db_session, client_id="shop")
    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": "shop",
            "redirect_uri": "https://client.example.com/callback",
            "code_challenge": "abc",
            "code_challenge_method": "S256",
            "screen": "signup",
        },
    )
    flow_id = extract_hidden_value(resp.text, "flow_id")
    resp = await client.post(
        "/signup",
        data={
            "flow_id": flow_id,
            "first_name": "Nia",
            "last_name": "Park",
            "email": "nia@example.com",
            "password": "password1234",
            "confirm_password": "password1234",
        },
    )
    assert resp.status_code == 400
    assert "too common" in resp.text


@pytest.mark.asyncio
async def test_admin_set_passwords_use_the_policy(client, db_session, default_policy):
    await create_admin(db_session)
    await client.post("/admin/api/login", json={"email": "admin@example.com", "password": "admin-password!"})
    await create_client(db_session, client_id="shop")
    resp = await client.post(
        "/admin/api/users",
        json={"client_id": "shop", "email": "bo@example.com", "password": "short-one", "confirm_password": "short-one"},
    )
    assert resp.status_code == 400
    assert "at least 12" in resp.json()["detail"]
