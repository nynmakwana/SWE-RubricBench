from __future__ import annotations

import asyncio

import httpx

from app.auth import create_tenant, insert_api_key
from app.config import Settings
from app.main import create_app
from app.models import Role


def _setup_app(tmp_db: str = ":memory:", handler=None):
    transport = httpx.MockTransport(handler or (lambda req: httpx.Response(200, json={"ok": True})))
    settings = Settings(db_path=tmp_db, clock=lambda: 1700000000.0, jitter=lambda upper: 0.0)
    app = create_app(settings=settings, transport=transport)
    create_tenant(app.state.db, "t_acme", "Acme Corp", 1700000000.0)
    raw_key, _ = insert_api_key(app.state.db, "k_admin", "t_acme", Role.ADMIN, 1700000000.0, "admin")
    return app, {"Authorization": f"Bearer {raw_key}"}


def test_healthz():
    app, _ = _setup_app()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            res = await client.get("/healthz")
            assert res.status_code == 200
            assert res.json() == {"status": "ok"}

    asyncio.run(_run())


def test_endpoint_event_and_delivery_flow():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="accepted")

    app, headers = _setup_app(handler=handler)

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ep_res = await client.post(
                "/v1/endpoints",
                json={"url": "https://hooks.example.test/webhook"},
                headers=headers,
            )
            assert ep_res.status_code == 201
            ep_id = ep_res.json()["id"]

            evt_res = await client.post(
                "/v1/events",
                json={"event_type": "invoice.paid", "payload": {"amount": 4200}},
                headers=headers,
            )
            assert evt_res.status_code == 201
            assert len(evt_res.json()["delivery_ids"]) == 1

            processed = await app.state.dispatcher.run_once()
            assert processed == 1
            assert len(seen) == 1
            assert seen[0].headers["X-LedgerFlow-Signature"].startswith("t=")

            page_res = await client.get(f"/v1/deliveries?endpoint_id={ep_id}", headers=headers)
            assert page_res.status_code == 200
            items = page_res.json()["items"]
            assert len(items) == 1
            assert items[0]["status"] == "delivered"

    asyncio.run(_run())
