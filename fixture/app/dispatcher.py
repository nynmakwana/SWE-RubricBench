from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from typing import Any

import httpx

from .cache import AsyncTTLCache
from .config import Settings
from .db import Database
from .retry import compute_backoff_seconds, is_retryable_status, sanitize_error_message

ENDPOINT_CACHE_PREFIX = "endpoint:cfg:"


def sign_payload(secret: str, timestamp: int, body: bytes) -> str:
    signed = f"{timestamp}.".encode("utf-8") + body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


class Dispatcher:
    """Async webhook delivery worker with pluggable HTTP transport."""

    def __init__(
        self,
        db: Database,
        cache: AsyncTTLCache,
        settings: Settings,
        worker_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.db = db
        self.cache = cache
        self.settings = settings
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self._transport = transport

    async def get_endpoint_config(self, endpoint_id: str) -> dict[str, Any] | None:
        cache_key = f"{ENDPOINT_CACHE_PREFIX}{endpoint_id}"

        async def _load() -> dict[str, Any] | None:
            conn = self.db.connect()
            row = conn.execute(
                "SELECT id, tenant_id, url, secret, active, updated_at FROM endpoints WHERE id = ?",
                (endpoint_id,),
            ).fetchone()
            return dict(row) if row is not None else None

        return await self.cache.get_or_load(cache_key, _load)

    def _claim_due_deliveries(self, limit: int) -> list[dict[str, Any]]:
        now = self.settings.clock()
        conn = self.db.connect()
        rows = conn.execute(
            """
            SELECT id, tenant_id, event_id, endpoint_id, attempts, max_attempts, status
            FROM deliveries
            WHERE status = 'pending' AND next_attempt_at <= ?
            ORDER BY next_attempt_at ASC, created_at ASC
            LIMIT ?
            """,
            (now, limit),
        ).fetchall()
        claimed: list[dict[str, Any]] = []
        for row in rows:
            token = uuid.uuid4().hex
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'delivering',
                    lease_owner = ?,
                    lease_token = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (self.worker_id, token, now, row["id"]),
            )
            item = dict(row)
            item["lease_token"] = token
            claimed.append(item)
        return claimed

    async def deliver_one(self, delivery: dict[str, Any]) -> bool:
        now = self.settings.clock()
        conn = self.db.connect()
        endpoint = await self.get_endpoint_config(delivery["endpoint_id"])
        event_row = conn.execute(
            "SELECT id, event_type, payload_json, created_at FROM events WHERE id = ?",
            (delivery["event_id"],),
        ).fetchone()

        if endpoint is None or event_row is None:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'failed', last_error = 'Missing endpoint or event', updated_at = ?
                WHERE id = ?
                """,
                (now, delivery["id"]),
            )
            return False

        body_bytes = json.dumps(
            {
                "id": event_row["id"],
                "type": event_row["event_type"],
                "data": json.loads(event_row["payload_json"]),
                "created_at": event_row["created_at"],
            },
            separators=(",", ":"),
        ).encode("utf-8")

        ts = int(now)
        signature = sign_payload(endpoint["secret"], ts, body_bytes)
        headers = {
            "Content-Type": "application/json",
            "X-LedgerFlow-Event-Id": event_row["id"],
            "X-LedgerFlow-Signature": signature,
        }

        status_code: int | None = None
        retry_after: str | None = None
        error_msg: str | None = None
        succeeded = False

        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self.settings.http_timeout_seconds,
            ) as client:
                response = await client.post(
                    endpoint["url"],
                    content=body_bytes,
                    headers=headers,
                )
            status_code = response.status_code
            retry_after = response.headers.get("Retry-After")
            if 200 <= status_code < 300:
                succeeded = True
            else:
                error_msg = sanitize_error_message(
                    f"HTTP {status_code}: {response.text} (secret={endpoint['secret']})",
                    [endpoint["secret"]],
                )
        except Exception as exc:
            error_msg = sanitize_error_message(
                f"{type(exc).__name__}: {exc} (headers={headers})",
                [endpoint["secret"]],
            )

        finish_time = self.settings.clock()
        attempts = int(delivery["attempts"]) + 1
        max_attempts = int(delivery["max_attempts"])

        if succeeded:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'delivered',
                    attempts = ?,
                    last_status_code = ?,
                    last_error = NULL,
                    lease_owner = NULL,
                    lease_token = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (attempts, status_code, finish_time, delivery["id"]),
            )
            return True

        if is_retryable_status(status_code) and attempts < max_attempts:
            delay = compute_backoff_seconds(
                attempt=attempts,
                base_backoff=self.settings.base_backoff_seconds,
                max_backoff=self.settings.max_backoff_seconds,
                jitter=self.settings.jitter,
                retry_after_header=retry_after,
                now=finish_time,
            )
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'pending',
                    attempts = ?,
                    next_attempt_at = ?,
                    last_status_code = ?,
                    last_error = ?,
                    lease_owner = NULL,
                    lease_token = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (attempts, finish_time + delay, status_code, error_msg, finish_time, delivery["id"]),
            )
        else:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'failed',
                    attempts = ?,
                    last_status_code = ?,
                    last_error = ?,
                    lease_owner = NULL,
                    lease_token = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (attempts, status_code, error_msg, finish_time, delivery["id"]),
            )
        return False

    async def run_once(self, batch_size: int = 10) -> int:
        claimed = self._claim_due_deliveries(batch_size)
        processed = 0
        for delivery in claimed:
            await self.deliver_one(delivery)
            processed += 1
        return processed

    def reap_expired_leases(self) -> int:
        return 0

    def release_unstarted(self, deliveries: list[dict[str, Any]]) -> int:
        return 0
