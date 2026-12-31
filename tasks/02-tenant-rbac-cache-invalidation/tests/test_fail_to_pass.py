from __future__ import annotations

import asyncio

import httpx

from app.auth import create_tenant, insert_api_key, resolve_api_key
from app.cache import AsyncTTLCache
from app.config import Settings
from app.main import create_app
from app.models import Role


def _setup(handler=None):
    box = [1700000000.0]
    transport = httpx.MockTransport(handler or (lambda req: httpx.Response(200, text="ok")))
    settings = Settings(
        db_path=":memory:",
        cache_ttl_seconds=60.0,
        clock=lambda: box[0],
        jitter=lambda u: 0.0,
    )
    app = create_app(settings=settings, transport=transport)
    create_tenant(app.state.db, "t_a", "Tenant A", box[0])
    create_tenant(app.state.db, "t_b", "Tenant B", box[0])
    admin_a, _ = insert_api_key(app.state.db, "ka_admin", "t_a", Role.ADMIN, box[0], "a-admin")
    admin_b, _ = insert_api_key(app.state.db, "kb_admin", "t_b", Role.ADMIN, box[0], "b-admin")
    return app, {"Authorization": f"Bearer {admin_a}"}, {"Authorization": f"Bearer {admin_b}"}, box


def test_revoked_api_key_rejected_immediately():
    app, headers_a, _, _ = _setup()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post("/v1/keys", json={"role": "operator", "label": "tmp"}, headers=headers_a)
            assert created.status_code == 201
            key_id = created.json()["id"]
            op_headers = {"Authorization": f"Bearer {created.json()['api_key']}"}

            # Warm auth cache
            r1 = await client.get("/v1/endpoints", headers=op_headers)
            assert r1.status_code == 200

            # Revoke key without advancing clock
            rev = await client.delete(f"/v1/keys/{key_id}", headers=headers_a)
            assert rev.status_code == 204

            r2 = await client.get("/v1/endpoints", headers=op_headers)
            assert r2.status_code == 401

    asyncio.run(_run())


def test_downgraded_role_enforced_immediately():
    app, headers_a, _, _ = _setup()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post("/v1/keys", json={"role": "operator", "label": "op"}, headers=headers_a)
            key_id = created.json()["id"]
            op_headers = {"Authorization": f"Bearer {created.json()['api_key']}"}

            # Operator can create endpoint (populates auth cache)
            r1 = await client.post(
                "/v1/endpoints",
                json={"url": "https://a.example.test/one"},
                headers=op_headers,
            )
            assert r1.status_code == 201

            # Downgrade to viewer
            patch = await client.patch(f"/v1/keys/{key_id}", json={"role": "viewer"}, headers=headers_a)
            assert patch.status_code == 200

            # Next write must immediately fail with 403
            r2 = await client.post(
                "/v1/endpoints",
                json={"url": "https://a.example.test/two"},
                headers=op_headers,
            )
            assert r2.status_code == 403

    asyncio.run(_run())


def test_cross_tenant_endpoint_read_and_delete_return_404():
    app, headers_a, headers_b, _ = _setup()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ep_b = await client.post(
                "/v1/endpoints",
                json={"url": "https://b.example.test/hook"},
                headers=headers_b,
            )
            assert ep_b.status_code == 201
            ep_b_id = ep_b.json()["id"]

            r_get = await client.get(f"/v1/endpoints/{ep_b_id}", headers=headers_a)
            assert r_get.status_code == 404

            r_del = await client.delete(f"/v1/endpoints/{ep_b_id}", headers=headers_a)
            assert r_del.status_code == 404

            # Still exists for tenant B
            assert (await client.get(f"/v1/endpoints/{ep_b_id}", headers=headers_b)).status_code == 200

    asyncio.run(_run())


def test_cross_tenant_delivery_read_and_retry_return_404():
    app, headers_a, headers_b, _ = _setup()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/v1/endpoints", json={"url": "https://b.example.test/h"}, headers=headers_b)
            evt_b = await client.post(
                "/v1/events",
                json={"event_type": "secret.event", "payload": {"x": 1}},
                headers=headers_b,
            )
            deliv_b_id = evt_b.json()["delivery_ids"][0]
            # Mark failed to confirm retry doesn't flip it
            app.state.db.connect().execute(
                "UPDATE deliveries SET status = 'failed' WHERE id = ?",
                (deliv_b_id,),
            )

            assert (await client.get(f"/v1/deliveries/{deliv_b_id}", headers=headers_a)).status_code == 404
            assert (await client.post(f"/v1/deliveries/{deliv_b_id}/retry", headers=headers_a)).status_code == 404

            row = app.state.db.connect().execute(
                "SELECT status FROM deliveries WHERE id = ?", (deliv_b_id,)
            ).fetchone()
            assert row["status"] == "failed"

    asyncio.run(_run())


def test_endpoint_secret_rotation_invalidates_dispatcher_cache():
    from app.dispatcher import sign_payload

    captured: list[tuple[str, bytes]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append((req.headers["X-LedgerFlow-Signature"], req.content))
        return httpx.Response(200, text="ok")

    app, headers_a, _, box = _setup(handler=handler)

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            old_secret = "whsec_old_secret_12345"
            ep = await client.post(
                "/v1/endpoints",
                json={"url": "https://a.example.test/hook", "secret": old_secret},
                headers=headers_a,
            )
            ep_id = ep.json()["id"]

            await client.post("/v1/events", json={"event_type": "e1", "payload": {}}, headers=headers_a)
            assert await app.state.dispatcher.run_once() == 1
            assert captured[0][0] == sign_payload(old_secret, int(box[0]), captured[0][1])

            rot = await client.post(f"/v1/endpoints/{ep_id}/rotate-secret", headers=headers_a)
            assert rot.status_code == 200
            new_secret = rot.json()["secret"]
            assert new_secret != old_secret

            await client.post("/v1/events", json={"event_type": "e2", "payload": {}}, headers=headers_a)
            assert await app.state.dispatcher.run_once() == 1
            expected_new = sign_payload(new_secret, int(box[0]), captured[1][1])
            assert captured[1][0] == expected_new

    asyncio.run(_run())


def test_cache_mutation_isolation_and_stampede_coalescing():
    app, _, _, box = _setup()
    raw_viewer, _ = insert_api_key(app.state.db, "k_view", "t_a", Role.VIEWER, box[0], "v")

    async def _run():
        # Mutation isolation
        p1 = await resolve_api_key(app.state.db, app.state.cache, raw_viewer)
        assert p1 is not None and p1["role"] == "viewer"
        p1["role"] = "admin"  # attempt cache poisoning

        p2 = await resolve_api_key(app.state.db, app.state.cache, raw_viewer)
        assert p2 is not None and p2["role"] == "viewer"

        # Stampede coalescing
        c = AsyncTTLCache(default_ttl=60.0, clock=lambda: box[0])
        load_calls = 0

        async def slow_loader():
            nonlocal load_calls
            load_calls += 1
            await asyncio.sleep(0.03)
            return {"role": "viewer", "nested": {"k": 1}}

        results = await asyncio.gather(*[c.get_or_load("hot:key", slow_loader) for _ in range(10)])
        assert load_calls == 1, f"Expected single coalesced load, got {load_calls}"
        assert all(r["role"] == "viewer" for r in results)
        # Ensure caller mutations don't affect others
        results[0]["nested"]["k"] = 999
        again = await c.get("hot:key")
        assert again["nested"]["k"] == 1

    asyncio.run(_run())
