from __future__ import annotations

import asyncio
import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from app.auth import create_tenant, insert_api_key
from app.config import Settings
from app.idempotency import compute_request_hash, release_key, reserve_key
from app.main import create_app
from app.models import Role


def _make_app(db_path: str, clock_box: list[float] | None = None, handler=None):
    box = clock_box if clock_box is not None else [1700000000.0]
    settings = Settings(
        db_path=db_path,
        clock=lambda: box[0],
        jitter=lambda upper: 0.0,
        idempotency_lease_seconds=30.0,
    )
    transport = httpx.MockTransport(handler or (lambda req: httpx.Response(200, json={"ok": True})))
    app = create_app(settings=settings, transport=transport)
    create_tenant(app.state.db, "t_a", "Tenant A", box[0])
    create_tenant(app.state.db, "t_b", "Tenant B", box[0])
    key_a, _ = insert_api_key(app.state.db, "k_a", "t_a", Role.ADMIN, box[0], "a")
    key_b, _ = insert_api_key(app.state.db, "k_b", "t_b", Role.ADMIN, box[0], "b")
    return app, {"Authorization": f"Bearer {key_a}"}, {"Authorization": f"Bearer {key_b}"}, box


def test_concurrent_same_key_creates_single_event():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "idem.db")
        app, headers_a, _, _ = _make_app(db_path)

        # First verify atomic DB-level reservation across distinct SQLite connections
        # using a Barrier so threads race directly into reserve_key simultaneously.
        from app.db import Database

        n_threads = 8
        barrier = threading.Barrier(n_threads)
        req_hash = compute_request_hash("invoice.paid", {"amount": 100}, None)

        def _worker():
            worker_db = Database(db_path)
            try:
                barrier.wait(timeout=5.0)
                return reserve_key(worker_db, "t_a", "race-key-1", req_hash, 1700000000.0, 30.0)
            finally:
                worker_db.close()

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            results = list(pool.map(lambda _: _worker(), range(n_threads)))

        new_count = sum(1 for r in results if r.state == "new")
        assert new_count == 1, f"Expected exactly 1 'new' reservation, got {new_count}: {results}"
        in_prog_count = sum(1 for r in results if r.state == "in_progress")
        assert in_prog_count == n_threads - 1

        # Also verify HTTP layer replay returns Idempotent-Replayed: true and single event row
        async def _http_check():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                await client.post(
                    "/v1/endpoints",
                    json={"url": "https://a.example.test/hook"},
                    headers=headers_a,
                )
                r1 = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"amount": 100}},
                    headers={**headers_a, "Idempotency-Key": "http-race-key"},
                )
                r2 = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"amount": 100}},
                    headers={**headers_a, "Idempotency-Key": "http-race-key"},
                )
                assert r1.status_code == 201
                assert r2.status_code == 201
                assert r2.json()["id"] == r1.json()["id"]
                assert r2.headers.get("Idempotent-Replayed", "").lower() == "true"

                events = app.state.db.connect().execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
                deliveries = app.state.db.connect().execute("SELECT COUNT(*) AS c FROM deliveries").fetchone()["c"]
                assert events == 1
                assert deliveries == 1

        asyncio.run(_http_check())
        app.state.db.close()


def test_payload_canonical_json_replay():
    with tempfile.TemporaryDirectory() as tmp:
        app, headers_a, _, _ = _make_app(str(Path(tmp) / "canon.db"))

        async def _run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                body1 = json.dumps({"event_type": "order.created", "payload": {"b": 2, "a": 1, "nested": {"y": True, "x": False}}})
                body2 = json.dumps({"payload": {"nested": {"x": False, "y": True}, "a": 1, "b": 2}, "event_type": "order.created"})
                r1 = await client.post(
                    "/v1/events",
                    content=body1,
                    headers={**headers_a, "Content-Type": "application/json", "Idempotency-Key": "canon-1"},
                )
                r2 = await client.post(
                    "/v1/events",
                    content=body2,
                    headers={**headers_a, "Content-Type": "application/json", "Idempotency-Key": "canon-1"},
                )
                assert r1.status_code == 201
                assert r2.status_code == 201
                assert r1.json()["id"] == r2.json()["id"]
                assert r2.headers.get("Idempotent-Replayed", "").lower() == "true"

        asyncio.run(_run())
        app.state.db.close()


def test_payload_mismatch_returns_409():
    with tempfile.TemporaryDirectory() as tmp:
        app, headers_a, _, _ = _make_app(str(Path(tmp) / "mismatch.db"))

        async def _run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r1 = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"amount": 100}},
                    headers={**headers_a, "Idempotency-Key": "dup-key"},
                )
                r2 = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"amount": 999}},
                    headers={**headers_a, "Idempotency-Key": "dup-key"},
                )
                r3 = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.refunded", "payload": {"amount": 100}},
                    headers={**headers_a, "Idempotency-Key": "dup-key"},
                )
                assert r1.status_code == 201
                assert r2.status_code == 409
                assert r3.status_code == 409
                cnt = app.state.db.connect().execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
                assert cnt == 1

        asyncio.run(_run())
        app.state.db.close()


def test_cross_tenant_key_isolation():
    with tempfile.TemporaryDirectory() as tmp:
        app, headers_a, headers_b, _ = _make_app(str(Path(tmp) / "tenant.db"))

        async def _run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                ra = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"tenant": "a"}},
                    headers={**headers_a, "Idempotency-Key": "shared-key"},
                )
                rb = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"tenant": "b"}},
                    headers={**headers_b, "Idempotency-Key": "shared-key"},
                )
                assert ra.status_code == 201
                assert rb.status_code == 201
                assert ra.json()["id"] != rb.json()["id"]
                assert ra.json()["tenant_id"] == "t_a"
                assert rb.json()["tenant_id"] == "t_b"
                assert rb.headers.get("Idempotent-Replayed", "").lower() != "true"

        asyncio.run(_run())
        app.state.db.close()


def test_failed_request_releases_key_for_retry():
    with tempfile.TemporaryDirectory() as tmp:
        app, _, _, box = _make_app(str(Path(tmp) / "release.db"))
        h = compute_request_hash("evt.x", {"v": 1}, None)
        first = reserve_key(app.state.db, "t_a", "flaky-key", h, box[0], 30.0)
        assert first.state == "new"
        # While active, duplicate reservation must be blocked as in_progress
        blocked = reserve_key(app.state.db, "t_a", "flaky-key", h, box[0], 30.0)
        assert blocked.state == "in_progress"
        release_key(app.state.db, "t_a", "flaky-key", first.record_id)
        second = reserve_key(app.state.db, "t_a", "flaky-key", h, box[0], 30.0)
        assert second.state == "new"
        app.state.db.close()


def test_expired_in_progress_lease_recovered():
    with tempfile.TemporaryDirectory() as tmp:
        app, headers_a, _, box = _make_app(str(Path(tmp) / "lease.db"))
        h = compute_request_hash("invoice.paid", {"amount": 50}, None)
        first = reserve_key(app.state.db, "t_a", "stuck-key", h, box[0], 30.0)
        assert first.state == "new"

        # Before expiry -> active conflict (409 over HTTP)
        box[0] += 10.0
        active = reserve_key(app.state.db, "t_a", "stuck-key", h, box[0], 30.0)
        assert active.state == "in_progress"

        async def _check_active_409():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"amount": 50}},
                    headers={**headers_a, "Idempotency-Key": "stuck-key"},
                )
                assert r.status_code == 409

        asyncio.run(_check_active_409())

        # Past expiry -> reclaimed cleanly and completed
        box[0] += 30.0

        async def _check_reclaim():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"amount": 50}},
                    headers={**headers_a, "Idempotency-Key": "stuck-key"},
                )
                assert r.status_code == 201
                r_replay = await client.post(
                    "/v1/events",
                    json={"event_type": "invoice.paid", "payload": {"amount": 50}},
                    headers={**headers_a, "Idempotency-Key": "stuck-key"},
                )
                assert r_replay.status_code == 201
                assert r_replay.json()["id"] == r.json()["id"]
                assert r_replay.headers.get("Idempotent-Replayed", "").lower() == "true"

        asyncio.run(_check_reclaim())
        app.state.db.close()
