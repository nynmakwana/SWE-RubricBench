from __future__ import annotations

import asyncio

import httpx

from app.auth import create_tenant, insert_api_key, resolve_api_key
from app.config import Settings
from app.main import create_app
from app.models import Role


def _setup():
    settings = Settings(db_path=":memory:", cache_ttl_seconds=60.0, clock=lambda: 1700000000.0)
    app = create_app(settings=settings, transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    create_tenant(app.state.db, "t_a", "Tenant A", 1700000000.0)
    admin_key, _ = insert_api_key(app.state.db, "k_adm", "t_a", Role.ADMIN, 1700000000.0, "adm")
    viewer_key, _ = insert_api_key(app.state.db, "k_vw", "t_a", Role.VIEWER, 1700000000.0, "vw")
    return app, admin_key, viewer_key


def test_auth_cache_hits_avoid_repeated_db_loads():
    app, admin_key, _ = _setup()

    async def _run():
        before = app.state.cache.stats()
        await resolve_api_key(app.state.db, app.state.cache, admin_key)
        await resolve_api_key(app.state.db, app.state.cache, admin_key)
        await resolve_api_key(app.state.db, app.state.cache, admin_key)
        after = app.state.cache.stats()
        assert after["hits"] - before["hits"] >= 2
        assert after["size"] >= 1

    asyncio.run(_run())


def test_same_tenant_crud_and_dispatch_still_work():
    app, admin_key, _ = _setup()
    headers = {"Authorization": f"Bearer {admin_key}"}

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ep = await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=headers)
            assert ep.status_code == 201
            ep_id = ep.json()["id"]
            assert (await client.get(f"/v1/endpoints/{ep_id}", headers=headers)).status_code == 200
            evt = await client.post("/v1/events", json={"event_type": "x", "payload": {}}, headers=headers)
            assert evt.status_code == 201
            assert await app.state.dispatcher.run_once() == 1
            assert (await client.delete(f"/v1/endpoints/{ep_id}", headers=headers)).status_code == 204

    asyncio.run(_run())


def test_viewer_cannot_create_endpoints_or_events():
    app, _, viewer_key = _setup()
    headers = {"Authorization": f"Bearer {viewer_key}"}

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=headers)).status_code == 403
            assert (await client.post("/v1/events", json={"event_type": "x", "payload": {}}, headers=headers)).status_code == 403

    asyncio.run(_run())
