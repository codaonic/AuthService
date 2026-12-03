"""Client ID Metadata Documents (CIMD).

A CIMD client's `client_id` IS an HTTPS URL, rather than an opaque string
this server assigned. That URL serves a JSON document describing the
client (redirect_uris, grant_types, etc.) -- the document's existence and
self-consistency (its own `client_id` field must match the URL it was
fetched from) is the registration. There's no POST /register step at all.

This is a newer alternative to Dynamic Client Registration (RFC 7591) --
the MCP authorization spec's 2026-07-28 revision prefers it and deprecated
DCR, though DCR remains supported (a MAY) for backward compatibility, and
this server still supports it too (see register.py).

The underlying IETF draft (draft-ietf-oauth-client-id-metadata-document)
is still active, not yet an RFC -- the document schema below matches every
implementation surveyed as of 2026-09, but could still shift before it's
finalized.
"""

import asyncio
import ipaddress
import json
import logging
import socket
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpcore
import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import log_event
from app.config import get_settings
from app.db.models import Client
from app.oidc.redirect_uris import validated_redirect_uris
from app.oidc.scope import self_registration_scope

logger = logging.getLogger("app.oidc.cimd")

ALLOWED_GRANT_TYPES = {"authorization_code", "refresh_token"}
FETCH_TIMEOUT_SECONDS = 5.0
# A simplification over full HTTP cache-header compliance (Cache-Control/ETag) --
# a fixed refetch interval is far less code and good enough for how often a
# client's own metadata realistically changes. Worth revisiting if that
# proves wrong in practice.
CACHE_TTL_SECONDS = 60 * 60
MAX_DOCUMENT_BYTES = 64 * 1024


async def _check_fetchable(url: str) -> None:
    """Refuse URLs that would make this server fetch something internal
    (SSRF): only public https hosts, no credentials, a real path."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise HTTPException(400, "invalid_client: client_id must be an https URL")
    if parts.path in ("", "/") or parts.fragment:
        raise HTTPException(400, "invalid_client: client_id must have a path and no fragment")
    if parts.port not in (None, 443):
        raise HTTPException(400, "invalid_client: client_id must use the standard https port")
    if get_settings().cimd_allow_private_hosts:
        return
    try:
        await _public_addresses(parts.hostname, 443)
    except OSError as exc:
        raise HTTPException(400, "invalid_client: client_id host can't be resolved") from exc
    except ValueError as exc:
        raise HTTPException(400, "invalid_client: client_id must point to a public host") from exc


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6 and (ip.ipv4_mapped or ip in _NAT64 or ip in _IPV4_COMPATIBLE):
        # IPv6 spellings of IPv4 addresses: judge them as the IPv4 they carry
        # (is_global reports some of these as public).
        return False
    return ip.is_global


async def _public_addresses(host: str, port: int) -> list[str]:
    """Resolve once; every answer must be public. Raises ValueError otherwise."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [info[4][0] for info in infos]
    if not addresses or not all(_is_public(a) for a in addresses):
        raise ValueError("non-public address")
    return addresses


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connects only to an address that has just passed the public-address
    check -- the lookup the check sees is the one used. Without this, the
    check and httpx would each resolve the name, and a DNS answer that
    changes between the two (rebinding) could point the fetch inside."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend):
        self._inner = inner

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            addresses = await _public_addresses(host, port)
        except (OSError, ValueError) as exc:
            raise httpcore.ConnectError(f"refusing to connect to {host}") from exc
        # TLS still verifies the certificate for `host` (httpcore uses the
        # URL's host for SNI and checking, not the address connected to).
        return await self._inner.connect_tcp(addresses[0], port, timeout, local_address, socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _transport() -> httpx.AsyncBaseTransport:
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    if get_settings().cimd_allow_private_hosts:
        return transport
    pool = getattr(transport, "_pool", None)
    backend = getattr(pool, "_network_backend", None)
    if backend is None:
        # Never fetch without the pin; fail closed if httpx changes inside.
        raise ValueError("cannot pin the CIMD fetch to a checked address")
    pool._network_backend = _PinnedBackend(backend)
    return transport


async def _fetch_document(url: str) -> dict:
    """GET the document: no redirects, at most MAX_DOCUMENT_BYTES."""
    async with httpx.AsyncClient(
        transport=_transport(), timeout=FETCH_TIMEOUT_SECONDS, follow_redirects=False, trust_env=False
    ) as http:
        async with http.stream("GET", url, headers={"Accept": "application/json"}) as resp:
            resp.raise_for_status()
            body = b""
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_DOCUMENT_BYTES:
                    raise ValueError("document too large")
    doc = json.loads(body)
    if not isinstance(doc, dict):
        raise ValueError("document is not a JSON object")
    return doc


def is_cimd_client_id(client_id: str) -> bool:
    return client_id.startswith("https://")


def _is_stale(client: Client) -> bool:
    if client.cimd_fetched_at is None:
        return True
    fetched_at = client.cimd_fetched_at
    if fetched_at.tzinfo is None:
        # Postgres round-trips DateTime(timezone=True) as UTC-aware; SQLite
        # (used in tests, and by anyone self-hosting on it) doesn't have a
        # real timezone-aware type and hands it back naive. We always write
        # this as UTC, so a naive value read back is UTC too.
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - fetched_at
    return age > timedelta(seconds=CACHE_TTL_SECONDS)


async def resolve_cimd_client(db: AsyncSession, client_id: str) -> Client:
    """Resolve a CIMD client_id to a (cached, upserted) Client row.

    Reuses the existing `clients` table rather than a separate code path --
    a resolved CIMD client behaves exactly like a DCR-registered one for
    everything downstream (consent, pools, redirect_uri validation).
    """
    result = await db.execute(select(Client).where(Client.client_id == client_id))
    existing = result.scalar_one_or_none()

    if existing is not None and existing.registration_method != "cimd":
        # A static or DCR client that happens to have a URL-shaped id is
        # never refetched, overwritten, or treated as a secretless CIMD client.
        return existing
    if existing is not None and not _is_stale(existing):
        return existing

    await _check_fetchable(client_id)
    try:
        doc = await _fetch_document(client_id)
    except (httpx.HTTPError, ValueError) as exc:
        if existing is not None:
            # Serve the stale cache rather than hard-failing every login
            # because the client's metadata host had one bad moment.
            logger.warning("CIMD refetch failed for %s, serving cached copy: %s", client_id, exc)
            return existing
        raise HTTPException(400, "invalid_client_metadata: could not fetch or parse CIMD document") from exc

    if doc.get("client_id") != client_id:
        raise HTTPException(400, "invalid_client_metadata: document client_id does not match its URL")

    try:
        redirect_uris = validated_redirect_uris(doc.get("redirect_uris") or [])
    except ValueError as exc:
        if existing is not None:
            logger.warning("CIMD document for %s has bad redirect_uris, serving cached copy: %s", client_id, exc)
            return existing
        raise HTTPException(400, f"invalid_client_metadata: {exc}") from exc
    grant_types = [g for g in doc.get("grant_types", ["authorization_code"]) if g in ALLOWED_GRANT_TYPES]
    if not grant_types:
        grant_types = ["authorization_code"]
    scope = self_registration_scope(doc.get("scope", "") if isinstance(doc.get("scope"), str) else "")
    application_type = doc.get("application_type", "native")
    client_name = doc.get("client_name") if isinstance(doc.get("client_name"), str) else None

    now = datetime.now(timezone.utc)

    if existing is not None:
        existing.redirect_uris = redirect_uris
        existing.grant_types = grant_types
        existing.allowed_scope = scope
        existing.application_type = application_type
        existing.client_name = client_name
        existing.cimd_fetched_at = now
    else:
        client = Client(
            user_pool_id=None,
            client_id=client_id,
            client_name=client_name,
            client_secret_hash=None,  # CIMD clients are always public -- no secret to hold
            client_type="public",
            redirect_uris=redirect_uris,
            grant_types=grant_types,
            allowed_scope=scope,
            registration_method="cimd",
            application_type=application_type,
            cimd_fetched_at=now,
        )
        db.add(client)
        await db.commit()
        await db.refresh(client)
        log_event("client_registered", client_id=client_id, registration_method="cimd", grant_types=grant_types)
        return client

    await db.commit()
    await db.refresh(existing)
    return existing
