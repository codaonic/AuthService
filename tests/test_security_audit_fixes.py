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

