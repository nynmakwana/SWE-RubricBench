from __future__ import annotations

import hashlib
import secrets
from typing import Any, Callable

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .cache import AsyncTTLCache
from .db import Database
from .models import Role

bearer_scheme = HTTPBearer(auto_error=False)

AUTH_CACHE_PREFIX = "auth:key:"


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    raw = f"lf_{secrets.token_urlsafe(24)}"
    prefix = raw[:11]
    return raw, prefix, hash_api_key(raw)


def create_tenant(db: Database, tenant_id: str, name: str, now: float) -> None:
    with db.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO tenants (id, name, created_at) VALUES (?, ?, ?)",
            (tenant_id, name, now),
        )


def insert_api_key(
    db: Database,
    key_id: str,
    tenant_id: str,
    role: Role,
    now: float,
    label: str = "",
) -> tuple[str, dict[str, Any]]:
    raw, prefix, key_hash = generate_api_key()
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO api_keys (id, tenant_id, key_prefix, key_hash, role, label, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (key_id, tenant_id, prefix, key_hash, role.value, label, now),
        )
    record = {
        "id": key_id,
        "tenant_id": tenant_id,
        "key_prefix": prefix,
        "key_hash": key_hash,
        "role": role.value,
        "label": label,
        "revoked_at": None,
        "created_at": now,
    }
    return raw, record


async def resolve_api_key(
    db: Database,
    cache: AsyncTTLCache,
    raw_key: str,
) -> dict[str, Any] | None:
    key_hash = hash_api_key(raw_key)
    cache_key = f"{AUTH_CACHE_PREFIX}{key_hash}"

    async def _load() -> dict[str, Any] | None:
        conn = db.connect()
        row = conn.execute(
            """
            SELECT id, tenant_id, key_prefix, key_hash, role, label, revoked_at, created_at
            FROM api_keys
            WHERE key_hash = ?
            """,
            (key_hash,),
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        return dict(row)

    return await cache.get_or_load(cache_key, _load)


async def get_auth_context(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> dict[str, Any]:
    raw_key: str | None = None
    if credentials is not None and credentials.scheme.lower() == "bearer":
        raw_key = credentials.credentials
    else:
        raw_key = request.headers.get("X-API-Key")

    if not raw_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key",
        )

    db: Database = request.app.state.db
    cache: AsyncTTLCache = request.app.state.cache
    principal = await resolve_api_key(db, cache, raw_key)
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key",
        )
    return principal


def require_roles(*allowed_roles: Role) -> Callable[..., Any]:
    allowed = {r.value for r in allowed_roles}

    async def _dependency(
        principal: dict[str, Any] = Depends(get_auth_context),
    ) -> dict[str, Any]:
        if principal["role"] not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient role for this operation",
            )
        return principal

    return _dependency
