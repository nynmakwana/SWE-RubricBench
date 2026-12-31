from __future__ import annotations

import json
import secrets
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status

from .auth import insert_api_key, require_roles
from .cache import AsyncTTLCache
from .config import Settings
from .db import Database
from .idempotency import complete_key, compute_request_hash, release_key, reserve_key
from .models import (
    ApiKeyCreate,
    ApiKeyCreatedResponse,
    ApiKeyResponse,
    ApiKeyUpdate,
    DeliveryPage,
    DeliveryResponse,
    DeliveryStatus,
    EndpointCreate,
    EndpointResponse,
    EndpointSecretRotatedResponse,
    EventCreate,
    EventResponse,
    Role,
)
from .pagination import list_deliveries

router = APIRouter()


def _endpoint_row_to_response(row: Any) -> EndpointResponse:
    secret = row["secret"]
    preview = f"{secret[:4]}...{secret[-4:]}" if len(secret) >= 8 else "****"
    return EndpointResponse(
        id=row["id"],
        tenant_id=row["tenant_id"],
        url=row["url"],
        secret_preview=preview,
        active=bool(row["active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _delivery_row_to_response(row: Any) -> DeliveryResponse:
    return DeliveryResponse(
        id=row["id"],
        tenant_id=row["tenant_id"],
        event_id=row["event_id"],
        endpoint_id=row["endpoint_id"],
        status=DeliveryStatus(row["status"]),
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        next_attempt_at=row["next_attempt_at"],
        last_error=row["last_error"],
        last_status_code=row["last_status_code"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.post("/v1/keys", response_model=ApiKeyCreatedResponse, status_code=status.HTTP_201_CREATED)
async def create_key_route(
    body: ApiKeyCreate,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN)),
) -> ApiKeyCreatedResponse:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    key_id = f"key_{uuid.uuid4().hex[:12]}"
    raw_key, record = insert_api_key(
        db=db,
        key_id=key_id,
        tenant_id=principal["tenant_id"],
        role=body.role,
        now=settings.clock(),
        label=body.label,
    )
    return ApiKeyCreatedResponse(
        id=record["id"],
        tenant_id=record["tenant_id"],
        key_prefix=record["key_prefix"],
        role=Role(record["role"]),
        label=record["label"],
        revoked_at=None,
        created_at=record["created_at"],
        api_key=raw_key,
    )


@router.patch("/v1/keys/{key_id}", response_model=ApiKeyResponse)
async def update_key_role_route(
    key_id: str,
    body: ApiKeyUpdate,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN)),
) -> ApiKeyResponse:
    db: Database = request.app.state.db
    with db.transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE id = ? AND tenant_id = ?",
            (key_id, principal["tenant_id"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="API key not found")
        conn.execute(
            "UPDATE api_keys SET role = ? WHERE id = ?",
            (body.role.value, key_id),
        )
        updated = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
    return ApiKeyResponse(
        id=updated["id"],
        tenant_id=updated["tenant_id"],
        key_prefix=updated["key_prefix"],
        role=Role(updated["role"]),
        label=updated["label"],
        revoked_at=updated["revoked_at"],
        created_at=updated["created_at"],
    )


@router.delete("/v1/keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_key_route(
    key_id: str,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN)),
) -> Response:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    with db.transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE id = ? AND tenant_id = ?",
            (key_id, principal["tenant_id"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="API key not found")
        conn.execute(
            "UPDATE api_keys SET revoked_at = ? WHERE id = ?",
            (settings.clock(), key_id),
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/v1/endpoints", response_model=EndpointResponse, status_code=status.HTTP_201_CREATED)
async def create_endpoint_route(
    body: EndpointCreate,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN, Role.OPERATOR)),
) -> EndpointResponse:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    now = settings.clock()
    endpoint_id = f"ep_{uuid.uuid4().hex[:12]}"
    secret = body.secret or f"whsec_{secrets.token_urlsafe(24)}"
    with db.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO endpoints (id, tenant_id, url, secret, active, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (endpoint_id, principal["tenant_id"], body.url, secret, int(body.active), now, now),
        )
        row = conn.execute("SELECT * FROM endpoints WHERE id = ?", (endpoint_id,)).fetchone()
    return _endpoint_row_to_response(row)


@router.get("/v1/endpoints", response_model=list[EndpointResponse])
async def list_endpoints_route(
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN, Role.OPERATOR, Role.VIEWER)),
) -> list[EndpointResponse]:
    db: Database = request.app.state.db
    rows = db.connect().execute(
        "SELECT * FROM endpoints WHERE tenant_id = ? ORDER BY created_at DESC",
        (principal["tenant_id"],),
    ).fetchall()
    return [_endpoint_row_to_response(r) for r in rows]


@router.get("/v1/endpoints/{endpoint_id}", response_model=EndpointResponse)
async def get_endpoint_route(
    endpoint_id: str,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN, Role.OPERATOR, Role.VIEWER)),
) -> EndpointResponse:
    db: Database = request.app.state.db
    row = db.connect().execute(
        "SELECT * FROM endpoints WHERE id = ?",
        (endpoint_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Endpoint not found")
    return _endpoint_row_to_response(row)


@router.post("/v1/endpoints/{endpoint_id}/rotate-secret", response_model=EndpointSecretRotatedResponse)
async def rotate_endpoint_secret_route(
    endpoint_id: str,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN)),
) -> EndpointSecretRotatedResponse:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    new_secret = f"whsec_{secrets.token_urlsafe(24)}"
    with db.transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM endpoints WHERE id = ? AND tenant_id = ?",
            (endpoint_id, principal["tenant_id"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Endpoint not found")
        conn.execute(
            "UPDATE endpoints SET secret = ?, updated_at = ? WHERE id = ?",
            (new_secret, settings.clock(), endpoint_id),
        )
        updated = conn.execute("SELECT * FROM endpoints WHERE id = ?", (endpoint_id,)).fetchone()
    base = _endpoint_row_to_response(updated)
    return EndpointSecretRotatedResponse(**base.model_dump(), secret=new_secret)


@router.delete("/v1/endpoints/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_endpoint_route(
    endpoint_id: str,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN)),
) -> Response:
    db: Database = request.app.state.db
    with db.transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT id FROM endpoints WHERE id = ?",
            (endpoint_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Endpoint not found")
        conn.execute("DELETE FROM endpoints WHERE id = ?", (endpoint_id,))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/v1/events", response_model=EventResponse, status_code=status.HTTP_201_CREATED)
async def ingest_event_route(
    body: EventCreate,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN, Role.OPERATOR)),
) -> Any:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    now = settings.clock()
    tenant_id = principal["tenant_id"]

    lookup = None
    request_hash = None
    if idempotency_key:
        request_hash = compute_request_hash(body.event_type, body.payload, body.endpoint_ids)
        lookup = reserve_key(
            db=db,
            tenant_id=tenant_id,
            key=idempotency_key,
            request_hash=request_hash,
            now=now,
            lease_seconds=settings.idempotency_lease_seconds,
        )
        if lookup.state == "replay" and lookup.response_body is not None:
            response.status_code = lookup.status_code or 200
            return lookup.response_body

    try:
        event_id = f"evt_{uuid.uuid4().hex[:12]}"
        delivery_ids: list[str] = []
        with db.transaction(immediate=True) as conn:
            if body.endpoint_ids is not None:
                placeholders = ",".join("?" for _ in body.endpoint_ids)
                ep_rows = conn.execute(
                    f"""
                    SELECT id FROM endpoints
                    WHERE tenant_id = ? AND active = 1 AND id IN ({placeholders})
                    """,
                    [tenant_id, *body.endpoint_ids],
                ).fetchall() if body.endpoint_ids else []
            else:
                ep_rows = conn.execute(
                    "SELECT id FROM endpoints WHERE tenant_id = ? AND active = 1",
                    (tenant_id,),
                ).fetchall()

            conn.execute(
                """
                INSERT INTO events (id, tenant_id, event_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (event_id, tenant_id, body.event_type, json.dumps(body.payload), now),
            )
            for ep in ep_rows:
                deliv_id = f"del_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO deliveries
                        (id, tenant_id, event_id, endpoint_id, status, attempts,
                         max_attempts, next_attempt_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                    """,
                    (deliv_id, tenant_id, event_id, ep["id"], settings.max_delivery_attempts, now, now, now),
                )
                delivery_ids.append(deliv_id)

        result = EventResponse(
            id=event_id,
            tenant_id=tenant_id,
            event_type=body.event_type,
            payload=body.payload,
            delivery_ids=delivery_ids,
            created_at=now,
        )
        if idempotency_key:
            complete_key(
                db=db,
                tenant_id=tenant_id,
                key=idempotency_key,
                record_id=lookup.record_id if lookup else None,
                status_code=status.HTTP_201_CREATED,
                response_body=result.model_dump(),
                now=now,
            )
        return result
    except Exception:
        if idempotency_key:
            release_key(db, tenant_id, idempotency_key, lookup.record_id if lookup else None)
        raise


@router.get("/v1/deliveries", response_model=DeliveryPage)
async def list_deliveries_route(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    event_id: str | None = Query(default=None),
    endpoint_id: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20),
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN, Role.OPERATOR, Role.VIEWER)),
) -> DeliveryPage:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    return list_deliveries(
        db=db,
        tenant_id=principal["tenant_id"],
        cursor_secret=settings.cursor_secret,
        status_filter=status_filter,
        event_id=event_id,
        endpoint_id=endpoint_id,
        cursor=cursor,
        limit=limit,
    )


@router.get("/v1/deliveries/{delivery_id}", response_model=DeliveryResponse)
async def get_delivery_route(
    delivery_id: str,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN, Role.OPERATOR, Role.VIEWER)),
) -> DeliveryResponse:
    db: Database = request.app.state.db
    row = db.connect().execute(
        "SELECT * FROM deliveries WHERE id = ?",
        (delivery_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    return _delivery_row_to_response(row)


@router.post("/v1/deliveries/{delivery_id}/retry", response_model=DeliveryResponse)
async def retry_delivery_route(
    delivery_id: str,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN, Role.OPERATOR)),
) -> DeliveryResponse:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    now = settings.clock()
    with db.transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE id = ?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Delivery not found")
        conn.execute(
            """
            UPDATE deliveries
            SET status = 'pending', next_attempt_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, now, delivery_id),
        )
        updated = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    return _delivery_row_to_response(updated)


@router.post("/v1/deliveries/{delivery_id}/replay", response_model=DeliveryResponse)
async def replay_dead_letter_route(
    delivery_id: str,
    request: Request,
    principal: dict[str, Any] = Depends(require_roles(Role.ADMIN, Role.OPERATOR, Role.VIEWER)),
) -> DeliveryResponse:
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    now = settings.clock()
    with db.transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE id = ? AND tenant_id = ?",
            (delivery_id, principal["tenant_id"]),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Delivery not found")
        conn.execute(
            """
            UPDATE deliveries
            SET status = 'pending', next_attempt_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now, now, delivery_id),
        )
        updated = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
    return _delivery_row_to_response(updated)
