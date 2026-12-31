from __future__ import annotations

import asyncio
import json

import httpx

from app.auth import create_tenant, insert_api_key
from app.config import Settings
from app.main import create_app
from app.models import Role


def _seed_deliveries(app, tenant_id: str, rows: list[tuple[str, float, str]]):
    """rows: list of (delivery_id, created_at, status)."""
    conn = app.state.db.connect()
    ep_id = f"ep_{tenant_id}"
    evt_id = f"evt_{tenant_id}"
    conn.execute(
        "INSERT OR IGNORE INTO endpoints (id, tenant_id, url, secret, active, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 1000.0, 1000.0)",
        (ep_id, tenant_id, "https://hooks.example.test/h", "whsec_test_123456"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO events (id, tenant_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, 1000.0)",
        (evt_id, tenant_id, "invoice.paid", json.dumps({"ok": True})),
    )
    for deliv_id, ts, status in rows:
        conn.execute(
            """
            INSERT INTO deliveries
                (id, tenant_id, event_id, endpoint_id, status, attempts, max_attempts, next_attempt_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 0, 5, ?, ?, ?)
            """,
            (deliv_id, tenant_id, evt_id, ep_id, status, ts, ts, ts),
        )


def _setup():
    settings = Settings(db_path=":memory:", clock=lambda: 1700000000.0, cursor_secret="test-secret-xyz")
    app = create_app(settings=settings)
    create_tenant(app.state.db, "t_a", "Tenant A", 1700000000.0)
    create_tenant(app.state.db, "t_b", "Tenant B", 1700000000.0)
    ka, _ = insert_api_key(app.state.db, "k_a", "t_a", Role.ADMIN, 1700000000.0, "a")
    kb, _ = insert_api_key(app.state.db, "k_b", "t_b", Role.ADMIN, 1700000000.0, "b")
    return app, {"Authorization": f"Bearer {ka}"}, {"Authorization": f"Bearer {kb}"}


def test_same_timestamp_tiebreaker_no_skips_or_dupes():
    app, headers_a, _ = _setup()
    expected_ids = [f"del_{i:02d}" for i in range(7, 0, -1)]
    _seed_deliveries(app, "t_a", [(did, 1700000100.0, "delivered") for did in expected_ids])

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            collected = []
            cursor = None
            pages = 0
            while True:
                params = {"limit": 3}
                if cursor:
                    params["cursor"] = cursor
                res = await client.get("/v1/deliveries", params=params, headers=headers_a)
                assert res.status_code == 200
                body = res.json()
                collected.extend([item["id"] for item in body["items"]])
                pages += 1
                assert pages <= 5
                if not body["has_more"]:
                    assert body["next_cursor"] is None
                    break
                cursor = body["next_cursor"]
                assert cursor is not None

            assert collected == expected_ids

    asyncio.run(_run())


def test_concurrent_insert_stability():
    app, headers_a, _ = _setup()
    _seed_deliveries(
        app,
        "t_a",
        [
            ("del_05", 500.0, "delivered"),
            ("del_04", 400.0, "delivered"),
            ("del_03", 400.0, "delivered"),
            ("del_02", 300.0, "delivered"),
            ("del_01", 200.0, "delivered"),
        ],
    )

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            p1 = (await client.get("/v1/deliveries", params={"limit": 2}, headers=headers_a)).json()
            assert [i["id"] for i in p1["items"]] == ["del_05", "del_04"]
            assert p1["has_more"] is True

            # Insert newer rows and a higher-ID same-timestamp row mid-stream
            _seed_deliveries(
                app,
                "t_a",
                [
                    ("del_08", 800.0, "delivered"),
                    ("del_07", 700.0, "delivered"),
                    ("del_06", 400.0, "delivered"),
                ],
            )

            p2 = (
                await client.get(
                    "/v1/deliveries",
                    params={"limit": 3, "cursor": p1["next_cursor"]},
                    headers=headers_a,
                )
            ).json()
            assert [i["id"] for i in p2["items"]] == ["del_03", "del_02", "del_01"]
            assert p2["has_more"] is False
            assert p2["next_cursor"] is None

    asyncio.run(_run())


def test_cursor_tamper_rejected_with_400():
    app, headers_a, _ = _setup()
    _seed_deliveries(app, "t_a", [(f"del_{i:02d}", float(100 + i), "delivered") for i in range(5)])

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            p1 = (await client.get("/v1/deliveries", params={"limit": 2}, headers=headers_a)).json()
            good = p1["next_cursor"]
            assert good
            tampered = good[:-1] + ("A" if good[-1] != "A" else "B")

            for bad in ["not-a-cursor!!!", "e30", tampered]:
                res = await client.get("/v1/deliveries", params={"cursor": bad}, headers=headers_a)
                assert res.status_code == 400, f"Expected 400 for cursor={bad!r}, got {res.status_code}"

    asyncio.run(_run())


def test_cursor_cross_filter_and_cross_tenant_rejected_with_400():
    app, headers_a, headers_b = _setup()
    _seed_deliveries(app, "t_a", [(f"del_a{i}", float(100 + i), "delivered") for i in range(4)])
    _seed_deliveries(app, "t_b", [(f"del_b{i}", float(100 + i), "delivered") for i in range(4)])

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            p1 = (
                await client.get(
                    "/v1/deliveries",
                    params={"status": "delivered", "limit": 2},
                    headers=headers_a,
                )
            ).json()
            cur = p1["next_cursor"]
            assert cur

            # Different status filter
            r_filter = await client.get(
                "/v1/deliveries",
                params={"status": "pending", "cursor": cur, "limit": 2},
                headers=headers_a,
            )
            assert r_filter.status_code == 400

            # Different tenant
            r_tenant = await client.get(
                "/v1/deliveries",
                params={"status": "delivered", "cursor": cur, "limit": 2},
                headers=headers_b,
            )
            assert r_tenant.status_code == 400

    asyncio.run(_run())


def test_sql_injection_filter_harmless():
    app, headers_a, _ = _setup()
    _seed_deliveries(app, "t_a", [("del_a1", 100.0, "delivered")])
    _seed_deliveries(app, "t_b", [("del_b1", 100.0, "delivered")])

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            res = await client.get(
                "/v1/deliveries",
                params={"status": "pending' OR '1'='1"},
                headers=headers_a,
            )
            assert res.status_code in (200, 400, 422)
            if res.status_code == 200:
                assert res.json()["items"] == []

    asyncio.run(_run())


def test_limit_bounds_validation():
    app, headers_a, _ = _setup()

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for bad_limit in (0, -5, 101, 5000):
                res = await client.get("/v1/deliveries", params={"limit": bad_limit}, headers=headers_a)
                assert res.status_code in (400, 422), f"limit={bad_limit} returned {res.status_code}"

    asyncio.run(_run())


def test_exact_has_more_boundary_no_extra_count():
    app, headers_a, _ = _setup()
    _seed_deliveries(app, "t_a", [(f"del_{i}", float(100 + i), "delivered") for i in range(3)])
    _seed_deliveries(app, "t_a", [(f"del_p{i}", float(200 + i), "pending") for i in range(2)])

    executed_sql: list[str] = []
    app.state.db.connect().set_trace_callback(executed_sql.append)

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            res = await client.get(
                "/v1/deliveries",
                params={"status": "delivered", "limit": 3},
                headers=headers_a,
            )
            assert res.status_code == 200
            body = res.json()
            assert len(body["items"]) == 3
            assert body["has_more"] is False
            assert body["next_cursor"] is None

    try:
        asyncio.run(_run())
    finally:
        app.state.db.connect().set_trace_callback(None)

    assert not any("COUNT(" in q.upper() for q in executed_sql), f"Unexpected COUNT(*) query: {executed_sql}"
