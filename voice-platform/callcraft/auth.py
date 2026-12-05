"""API keys: shown once at creation, stored as SHA-256 of the full key."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from callcraft.db import get_session
from callcraft.models import ApiKey, Organization


def new_api_key() -> tuple[str, str, str]:
    """Return (full_key, prefix, hash)."""
    prefix = secrets.token_hex(4)
    full = f"cc_live_{prefix}_{secrets.token_urlsafe(32)}"
    return full, prefix, hashlib.sha256(full.encode()).hexdigest()


def _parse(full: str) -> str | None:
    parts = full.split("_")
    if len(parts) < 4 or parts[0] != "cc" or parts[1] != "live":
        return None
    return parts[2]


async def current_org(
    request: Request,
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Organization:
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "invalid or missing API key",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not authorization or not authorization.lower().startswith("bearer "):
        raise unauthorized
    token = authorization[7:].strip()
    prefix = _parse(token)
    if prefix is None:
        raise unauthorized
    digest = hashlib.sha256(token.encode()).hexdigest()
    keys = (
        (
            await session.execute(
                select(ApiKey).where(ApiKey.prefix == prefix, ApiKey.revoked_at.is_(None))
            )
        )
        .scalars()
        .all()
    )
    for key in keys:
        if hmac.compare_digest(key.secret_hash, digest):
            org = await session.get(Organization, key.organization_id)
            if org is not None:
                request.state.actor = key.id
                return org
    raise unauthorized
