from __future__ import annotations

import asyncio

import httpx

from app.auth import create_tenant, insert_api_key
from app.config import Settings
from app.main import create_app
from app.models import Role


def _make_app(handler=None):
    transport = httpx.MockTransport(handler or (lambda req: httpx.Response(200, json={"ok": True})))
    settings = Settings(db_path=":memory:", clock=lambda: 1700000000.0, jitter=lambda u: 0.0)
    app = create_app(settings=settings, transport=transport)
    create_tenant(app.state.db, "t_a", "Tenant A", 1700000000.0)
    raw_key, _ = insert_api_key(app.state.db, "k_a", "t_a", Role.ADMIN, 1700000000.0, "a")
    return app, {"Authorization": f"Bearer {raw_key}"}


def test_event_without_idempotency_key_creates_distinct_events():
    app, headers = _make_app()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r1 = await client.post("/v1/events", json={"event_type": "ping", "payload": {}}, headers=headers)
            r2 = await client.post("/v1/events", json={"event_type": "ping", "payload": {}}, headers=headers)
            assert r1.status_code == 201 and r2.status_code == 201
            assert r1.json()["id"] != r2.json()["id"]

    asyncio.run(_run())


def test_idempotent_event_dispatches_webhook():
    called = []
    app, headers = _make_app(handler=lambda req: (called.append(req), httpx.Response(200))[1])

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=headers)
            r = await client.post(
                "/v1/events",
                json={"event_type": "invoice.sent", "payload": {"id": 7}},
                headers={**headers, "Idempotency-Key": "dispatch-1"},
            )
            assert r.status_code == 201
            assert len(r.json()["delivery_ids"]) == 1
            count = await app.state.dispatcher.run_once()
            assert count == 1
            assert len(called) == 1

    asyncio.run(_run())


def test_healthz_and_auth_required():
    app, _ = _make_app()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.post("/v1/events", json={"event_type": "x"})).status_code == 401

    asyncio.run(_run())
