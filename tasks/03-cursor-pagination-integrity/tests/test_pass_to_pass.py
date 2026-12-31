from __future__ import annotations

import asyncio
import json

import httpx

from app.auth import create_tenant, insert_api_key
from app.config import Settings
from app.main import create_app
from app.models import Role


def _setup():
    settings = Settings(db_path=":memory:", clock=lambda: 1700000000.0, cursor_secret="p2p-secret")
    app = create_app(settings=settings)
    create_tenant(app.state.db, "t_a", "Tenant A", 1700000000.0)
    create_tenant(app.state.db, "t_b", "Tenant B", 1700000000.0)
    ka, _ = insert_api_key(app.state.db, "k_a", "t_a", Role.ADMIN, 1700000000.0, "a")
    return app, {"Authorization": f"Bearer {ka}"}


def _add(app, did: str, tid: str, ep: str, status: str, ts: float):
    conn = app.state.db.connect()
    conn.execute(
        "INSERT OR IGNORE INTO endpoints (id, tenant_id, url, secret, active, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 1.0, 1.0)",
        (ep, tid, "https://h.test", "whsec_12345678"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO events (id, tenant_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, 1.0)",
        (f"evt_{tid}", tid, "t", json.dumps({})),
    )
    conn.execute(
        """
        INSERT INTO deliveries
            (id, tenant_id, event_id, endpoint_id, status, attempts, max_attempts, next_attempt_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 0, 5, ?, ?, ?)
        """,
        (did, tid, f"evt_{tid}", ep, status, ts, ts, ts),
    )


def test_empty_page_returns_empty_items_and_no_cursor():
    app, headers = _setup()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            res = await client.get("/v1/deliveries", headers=headers)
            assert res.status_code == 200
            assert res.json() == {"items": [], "next_cursor": None, "has_more": False}

    asyncio.run(_run())


def test_valid_status_and_endpoint_filters_work():
    app, headers = _setup()
    _add(app, "d1", "t_a", "ep1", "delivered", 10.0)
    _add(app, "d2", "t_a", "ep1", "pending", 20.0)
    _add(app, "d3", "t_a", "ep2", "delivered", 30.0)

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            res = await client.get(
                "/v1/deliveries",
                params={"status": "delivered", "endpoint_id": "ep1"},
                headers=headers,
            )
            assert res.status_code == 200
            assert [i["id"] for i in res.json()["items"]] == ["d1"]

    asyncio.run(_run())


def test_tenant_isolation_in_list_deliveries():
    app, headers = _setup()
    _add(app, "d_a", "t_a", "epa", "delivered", 10.0)
    _add(app, "d_b", "t_b", "epb", "delivered", 20.0)

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            res = await client.get("/v1/deliveries", headers=headers)
            assert res.status_code == 200
            assert [i["id"] for i in res.json()["items"]] == ["d_a"]

    asyncio.run(_run())
