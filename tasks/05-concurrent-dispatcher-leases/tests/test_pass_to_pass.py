from __future__ import annotations

import asyncio
import json

import httpx

from app.cache import AsyncTTLCache
from app.config import Settings
from app.db import Database
from app.dispatcher import Dispatcher, sign_payload


def _setup(handler):
    now = 1700000000.0
    db = Database(":memory:")
    conn = db.connect()
    conn.execute("INSERT INTO tenants (id, name, created_at) VALUES ('t_a', 'Acme', ?)", (now,))
    conn.execute(
        "INSERT INTO endpoints (id, tenant_id, url, secret, active, created_at, updated_at) VALUES ('ep1', 't_a', 'https://hook.test/h', 'whsec_p2p_secret_1', 1, ?, ?)",
        (now, now),
    )
    settings = Settings(db_path=":memory:", clock=lambda: now, jitter=lambda u: 0.0, max_delivery_attempts=2)
    worker = Dispatcher(db, AsyncTTLCache(clock=lambda: now), settings, transport=httpx.MockTransport(handler))
    return db, worker, now


def _enqueue(db: Database, idx: int, now: float) -> str:
    conn = db.connect()
    ev = f"evt_{idx}"
    dl = f"del_{idx}"
    conn.execute("INSERT INTO events (id, tenant_id, event_type, payload_json, created_at) VALUES (?, 't_a', 'e', ?, ?)", (ev, json.dumps({"i": idx}), now))
    conn.execute(
        "INSERT INTO deliveries (id, tenant_id, event_id, endpoint_id, status, attempts, max_attempts, next_attempt_at, created_at, updated_at) VALUES (?, 't_a', ?, 'ep1', 'pending', 0, 2, ?, ?, ?)",
        (dl, ev, now, now, now),
    )
    return dl


def test_single_worker_delivers_pending_batch():
    db, worker, now = _setup(lambda req: httpx.Response(200))
    _enqueue(db, 1, now)
    _enqueue(db, 2, now)
    assert asyncio.run(worker.run_once(batch_size=5)) == 2
    statuses = [r["status"] for r in db.connect().execute("SELECT status FROM deliveries").fetchall()]
    assert statuses == ["delivered", "delivered"]


def test_hmac_signature_and_headers_preserved():
    seen = []
    db, worker, now = _setup(lambda req: (seen.append(req), httpx.Response(200))[1])
    _enqueue(db, 1, now)
    asyncio.run(worker.run_once(batch_size=1))
    assert len(seen) == 1
    assert seen[0].headers["X-LedgerFlow-Event-Id"] == "evt_1"
    assert seen[0].headers["X-LedgerFlow-Signature"] == sign_payload("whsec_p2p_secret_1", int(now), seen[0].content)


def test_retry_and_failure_updates_still_work():
    db, worker, now = _setup(lambda req: httpx.Response(500, text="boom"))
    dl = _enqueue(db, 1, now)
    asyncio.run(worker.run_once(batch_size=1))
    row = db.connect().execute("SELECT status, attempts FROM deliveries WHERE id=?", (dl,)).fetchone()
    assert row["status"] == "pending" and row["attempts"] == 1
