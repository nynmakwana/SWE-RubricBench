from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .db import Database


@dataclass
class IdempotencyLookup:
    state: str  # "new" | "replay" | "conflict" | "in_progress"
    status_code: int | None = None
    response_body: dict[str, Any] | None = None
    record_id: int | None = None


def compute_request_hash(event_type: str, payload: dict[str, Any], endpoint_ids: list[str] | None) -> str:
    raw = json.dumps(
        {"event_type": event_type, "payload": payload, "endpoint_ids": endpoint_ids}
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reserve_key(
    db: Database,
    tenant_id: str,
    key: str,
    request_hash: str,
    now: float,
    lease_seconds: float,
) -> IdempotencyLookup:
    conn = db.connect()
    row = conn.execute(
        """
        SELECT id, request_hash, status, response_status, response_body, locked_until
        FROM idempotency_keys
        WHERE key = ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (key,),
    ).fetchone()

    if row is not None and row["status"] == "completed" and row["response_body"]:
        return IdempotencyLookup(
            state="replay",
            status_code=row["response_status"] or 200,
            response_body=json.loads(row["response_body"]),
            record_id=row["id"],
        )

    cursor = conn.execute(
        """
        INSERT INTO idempotency_keys
            (tenant_id, key, request_hash, status, locked_until, created_at, updated_at)
        VALUES (?, ?, ?, 'in_progress', ?, ?, ?)
        """,
        (tenant_id, key, request_hash, now + lease_seconds, now, now),
    )
    return IdempotencyLookup(state="new", record_id=cursor.lastrowid)


def complete_key(
    db: Database,
    tenant_id: str,
    key: str,
    record_id: int | None,
    status_code: int,
    response_body: dict[str, Any],
    now: float,
) -> None:
    conn = db.connect()
    body_json = json.dumps(response_body)
    if record_id is not None:
        conn.execute(
            """
            UPDATE idempotency_keys
            SET status = 'completed',
                response_status = ?,
                response_body = ?,
                locked_until = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (status_code, body_json, now, record_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO idempotency_keys
                (tenant_id, key, status, response_status, response_body, created_at, updated_at)
            VALUES (?, ?, 'completed', ?, ?, ?, ?)
            """,
            (tenant_id, key, status_code, body_json, now, now),
        )


def release_key(
    db: Database,
    tenant_id: str,
    key: str,
    record_id: int | None,
) -> None:
    # Intentionally left minimal in v1; stale in_progress rows expire lazily.
    return None
