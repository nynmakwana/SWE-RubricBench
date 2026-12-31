from __future__ import annotations

import asyncio

import httpx

from app.auth import create_tenant, insert_api_key
from app.config import Settings
from app.dispatcher import sign_payload
from app.main import create_app
from app.models import Role


def _setup(handler):
    box = [1700000000.0]
    settings = Settings(
        db_path=":memory:",
        clock=lambda: box[0],
        jitter=lambda u: 0.0,
        base_backoff_seconds=5.0,
        max_backoff_seconds=60.0,
        max_delivery_attempts=3,
    )
    app = create_app(settings=settings, transport=httpx.MockTransport(handler))
    create_tenant(app.state.db, "t_a", "Tenant A", box[0])
    ka, _ = insert_api_key(app.state.db, "k_a", "t_a", Role.ADMIN, box[0], "a")
    return app, {"Authorization": f"Bearer {ka}"}, box


def test_successful_2xx_delivery_marks_delivered():
    app, headers, _ = _setup(lambda req: httpx.Response(204))

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=headers)
            evt = await client.post("/v1/events", json={"event_type": "e", "payload": {}}, headers=headers)
            did = evt.json()["delivery_ids"][0]
            await app.state.dispatcher.run_once()
            row = app.state.db.connect().execute("SELECT status, attempts FROM deliveries WHERE id = ?", (did,)).fetchone()
            assert row["status"] == "delivered" and row["attempts"] == 1

    asyncio.run(_run())


def test_retryable_500_schedules_future_pending_attempt():
    app, headers, box = _setup(lambda req: httpx.Response(500, text="err"))

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=headers)
            evt = await client.post("/v1/events", json={"event_type": "e", "payload": {}}, headers=headers)
            did = evt.json()["delivery_ids"][0]
            await app.state.dispatcher.run_once()
            row = app.state.db.connect().execute("SELECT status, attempts, next_attempt_at FROM deliveries WHERE id = ?", (did,)).fetchone()
            assert row["status"] == "pending"
            assert row["attempts"] == 1
            assert row["next_attempt_at"] >= box[0]

    asyncio.run(_run())


def test_signature_header_still_valid():
    seen = []
    app, headers, box = _setup(lambda req: (seen.append(req), httpx.Response(200))[1])
    secret = "whsec_verify_hmac_12345"

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/v1/endpoints", json={"url": "https://a.example.test/h", "secret": secret}, headers=headers)
            await client.post("/v1/events", json={"event_type": "e", "payload": {"k": "v"}}, headers=headers)
            await app.state.dispatcher.run_once()
            assert len(seen) == 1
            assert seen[0].headers["X-LedgerFlow-Signature"] == sign_payload(secret, int(box[0]), seen[0].content)

    asyncio.run(_run())
