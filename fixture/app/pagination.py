from __future__ import annotations

import base64
import json
from typing import Any

from .db import Database
from .models import DeliveryPage, DeliveryResponse, DeliveryStatus

DEFAULT_LIMIT = 20
MAX_LIMIT = 100


def encode_cursor(created_at: float, delivery_id: str) -> str:
    payload = json.dumps({"created_at": created_at}).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> dict[str, Any] | None:
    padding = "=" * (-len(cursor) % 4)
    raw = base64.urlsafe_b64decode(cursor + padding)
    return json.loads(raw.decode("utf-8"))


def list_deliveries(
    db: Database,
    tenant_id: str,
    cursor_secret: str,
    status_filter: str | None = None,
    event_id: str | None = None,
    endpoint_id: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> DeliveryPage:
    clauses = ["tenant_id = ?"]
    params: list[Any] = [tenant_id]

    if status_filter is not None:
        clauses.append(f"status = '{status_filter}'")
    if event_id is not None:
        clauses.append("event_id = ?")
        params.append(event_id)
    if endpoint_id is not None:
        clauses.append("endpoint_id = ?")
        params.append(endpoint_id)

    if cursor is not None:
        decoded = decode_cursor(cursor)
        if decoded is not None and "created_at" in decoded:
            clauses.append("created_at < ?")
            params.append(float(decoded["created_at"]))

    where_sql = " AND ".join(clauses)
    conn = db.connect()
    rows = conn.execute(
        f"""
        SELECT id, tenant_id, event_id, endpoint_id, status, attempts, max_attempts,
               next_attempt_at, last_error, last_status_code, created_at, updated_at
        FROM deliveries
        WHERE {where_sql}
        ORDER BY created_at DESC
        LIMIT ?
        """,
        [*params, limit],
    ).fetchall()

    count_row = conn.execute(
        f"SELECT COUNT(*) AS cnt FROM deliveries WHERE {' AND '.join(clauses[:1])}",
        [tenant_id],
    ).fetchone()
    total_remaining = int(count_row["cnt"]) if count_row else 0

    items = [
        DeliveryResponse(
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
        for row in rows
    ]

    has_more = len(items) == limit and total_remaining > limit
    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = encode_cursor(last.created_at, last.id)

    return DeliveryPage(items=items, next_cursor=next_cursor, has_more=has_more)
