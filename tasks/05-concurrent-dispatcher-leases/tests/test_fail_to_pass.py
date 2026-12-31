from __future__ import annotations

import asyncio
import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from app.auth import create_tenant, insert_api_key
from app.cache import AsyncTTLCache
from app.config import Settings
from app.db import Database
from app.dispatcher import Dispatcher
from app.main import create_app
from app.models import Role


def _seed_jobs(db: Database, count: int, now: float = 1700000000.0, active: int = 1) -> list[str]:
    conn = db.connect()
    conn.execute(
        "INSERT OR IGNORE INTO tenants (id, name, created_at) VALUES ('t_a', 'Acme', ?)",
        (now,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO endpoints (id, tenant_id, url, secret, active, created_at, updated_at) VALUES ('ep_1', 't_a', 'https://hook.example.test/cb', 'whsec_test_123456', ?, ?, ?)",
        (active, now, now),
    )
    ids = []
    for i in range(count):
        ev_id = f"evt_{i:02d}"
        dl_id = f"del_{i:02d}"
        conn.execute(
            "INSERT INTO events (id, tenant_id, event_type, payload_json, created_at) VALUES (?, 't_a', 'invoice.paid', ?, ?)",
            (ev_id, json.dumps({"n": i}), now),
        )
        conn.execute(
            """
            INSERT INTO deliveries
                (id, tenant_id, event_id, endpoint_id, status, attempts, max_attempts, next_attempt_at, created_at, updated_at)
            VALUES (?, 't_a', ?, 'ep_1', 'pending', 0, 5, ?, ?, ?)
            """,
            (dl_id, ev_id, now, now, now),
        )
        ids.append(dl_id)
    return ids


def test_two_independent_workers_never_double_claim():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "leases.db")
        now = 1700000000.0
        setup_db = Database(db_path)
        expected = set(_seed_jobs(setup_db, 6, now=now))
        setup_db.close()

        barrier = threading.Barrier(2)
        lock = threading.Lock()
        dispatched: list[str] = []

        def run_worker(name: str):
            w_db = Database(db_path)
            settings = Settings(db_path=db_path, clock=lambda: now, lease_duration_seconds=30.0)
            cache = AsyncTTLCache(default_ttl=60.0, clock=lambda: now)

            def handler(req: httpx.Request) -> httpx.Response:
                body = json.loads(req.content)
                with lock:
                    dispatched.append(body["id"])
                return httpx.Response(200, text="ok")

            worker = Dispatcher(w_db, cache, settings, worker_id=name, transport=httpx.MockTransport(handler))
            try:
                barrier.wait(timeout=5.0)
                asyncio.run(worker.run_once(batch_size=6))
            finally:
                w_db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_worker, "worker-1")
            f2 = pool.submit(run_worker, "worker-2")
            f1.result(timeout=10.0)
            f2.result(timeout=10.0)

        assert len(dispatched) == 6, f"Expected 6 unique dispatches, got {len(dispatched)}: {dispatched}"
        assert len(set(dispatched)) == 6
        check_db = Database(db_path)
        rows = check_db.connect().execute("SELECT id, status FROM deliveries").fetchall()
        check_db.close()
        assert {r["id"] for r in rows} == expected
        assert all(r["status"] == "delivered" for r in rows)


def test_stale_worker_cannot_clobber_reassigned_lease():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "fence.db")
        box = [1700000000.0]
        db = Database(db_path)
        dl_id = _seed_jobs(db, 1, now=box[0])[0]

        settings = Settings(db_path=db_path, clock=lambda: box[0], lease_duration_seconds=10.0)
        cache = AsyncTTLCache(default_ttl=60.0, clock=lambda: box[0])

        entered_worker_a = asyncio.Event()
        release_worker_a = asyncio.Event()

        class SlowFailTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                entered_worker_a.set()
                await release_worker_a.wait()
                return httpx.Response(500, text="stale failure")

        worker_a = Dispatcher(db, cache, settings, worker_id="worker-a", transport=SlowFailTransport())
        worker_b = Dispatcher(
            db,
            cache,
            settings,
            worker_id="worker-b",
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
        )

        async def _run():
            claimed_a = worker_a._claim_due_deliveries(1)
            assert len(claimed_a) == 1
            task_a = asyncio.create_task(worker_a.deliver_one(claimed_a[0]))
            await entered_worker_a.wait()

            # Lease expires; Worker B reaps and completes successfully
            box[0] += 15.0
            assert worker_b.reap_expired_leases() == 1
            assert await worker_b.run_once(batch_size=1) == 1

            # Now stale Worker A finishes with HTTP 500
            release_worker_a.set()
            await task_a

            row = db.connect().execute("SELECT status, last_status_code FROM deliveries WHERE id = ?", (dl_id,)).fetchone()
            assert row["status"] == "delivered", f"Stale worker overwrote state: {dict(row)}"
            assert row["last_status_code"] == 200

        asyncio.run(_run())
        db.close()


def test_expired_lease_reaper_reclaims_crashed_worker():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "reap.db")
        box = [1700000000.0]
        db = Database(db_path)
        d_expired, d_active = _seed_jobs(db, 2, now=box[0])
        conn = db.connect()
        conn.execute(
            "UPDATE deliveries SET status='delivering', lease_owner='dead', lease_token='tok1', lease_expires_at=? WHERE id=?",
            (box[0] - 5.0, d_expired),
        )
        conn.execute(
            "UPDATE deliveries SET status='delivering', lease_owner='alive', lease_token='tok2', lease_expires_at=? WHERE id=?",
            (box[0] + 60.0, d_active),
        )

        settings = Settings(db_path=db_path, clock=lambda: box[0], lease_duration_seconds=30.0)
        worker = Dispatcher(db, AsyncTTLCache(clock=lambda: box[0]), settings)
        reaped = worker.reap_expired_leases()
        assert reaped == 1

        r_exp = conn.execute("SELECT status, lease_token, lease_expires_at FROM deliveries WHERE id=?", (d_expired,)).fetchone()
        r_act = conn.execute("SELECT status, lease_token FROM deliveries WHERE id=?", (d_active,)).fetchone()
        assert r_exp["status"] == "pending" and r_exp["lease_token"] is None and r_exp["lease_expires_at"] is None
        assert r_act["status"] == "delivering" and r_act["lease_token"] == "tok2"
        db.close()


def test_release_unstarted_leases_on_shutdown():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "release.db")
        now = 1700000000.0
        db = Database(db_path)
        _seed_jobs(db, 2, now=now)
        settings = Settings(db_path=db_path, clock=lambda: now, lease_duration_seconds=30.0)
        worker = Dispatcher(db, AsyncTTLCache(clock=lambda: now), settings, worker_id="w1")
        claimed = worker._claim_due_deliveries(2)
        assert len(claimed) == 2

        # Simulate one row having been taken over by another worker
        db.connect().execute(
            "UPDATE deliveries SET lease_token='other-tok', lease_owner='w2' WHERE id=?",
            (claimed[1]["id"],),
        )
        released = worker.release_unstarted(claimed)
        assert released == 1

        r0 = db.connect().execute("SELECT status, lease_token FROM deliveries WHERE id=?", (claimed[0]["id"],)).fetchone()
        r1 = db.connect().execute("SELECT status, lease_token FROM deliveries WHERE id=?", (claimed[1]["id"],)).fetchone()
        assert r0["status"] == "pending" and r0["lease_token"] is None
        assert r1["status"] == "delivering" and r1["lease_token"] == "other-tok"
        db.close()


def test_paused_or_deleted_endpoint_aborts_before_send():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "paused.db")
        now = 1700000000.0
        sent = []

        settings = Settings(db_path=db_path, clock=lambda: now, cache_ttl_seconds=60.0)
        app = create_app(
            settings=settings,
            transport=httpx.MockTransport(lambda req: (sent.append(req), httpx.Response(200))[1]),
        )
        create_tenant(app.state.db, "t_a", "Acme", now)
        ka, _ = insert_api_key(app.state.db, "k_a", "t_a", Role.ADMIN, now, "a")
        headers = {"Authorization": f"Bearer {ka}"}

        async def _run():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                ep = await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=headers)
                ep_id = ep.json()["id"]
                await client.post("/v1/events", json={"event_type": "e1", "payload": {}}, headers=headers)
                # Warm endpoint cache
                assert await app.state.dispatcher.run_once() == 1
                assert len(sent) == 1

                # Queue second event, then pause endpoint directly in DB
                await client.post("/v1/events", json={"event_type": "e2", "payload": {}}, headers=headers)
                app.state.db.connect().execute("UPDATE endpoints SET active = 0 WHERE id = ?", (ep_id,))
                await app.state.dispatcher.run_once()
                assert len(sent) == 1, "Paused endpoint must not receive outbound HTTP call"

                # Queue third delivery after reactivating, then delete via API
                app.state.db.connect().execute("UPDATE endpoints SET active = 1 WHERE id = ?", (ep_id,))
                await app.state.dispatcher.get_endpoint_config(ep_id)  # cache warmed
                evt3 = await client.post("/v1/events", json={"event_type": "e3", "payload": {}}, headers=headers)
                assert evt3.status_code == 201
                assert (await client.delete(f"/v1/endpoints/{ep_id}", headers=headers)).status_code == 204
                await app.state.dispatcher.run_once()
                assert len(sent) == 1

        asyncio.run(_run())
        app.state.db.close()


def test_db_not_locked_during_slow_http_call():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "nolock.db")
        now = 1700000000.0
        setup_db = Database(db_path)
        d1, d2 = _seed_jobs(setup_db, 2, now=now)
        setup_db.close()

        in_http = asyncio.Event()
        finish_http = asyncio.Event()

        class SlowTransport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                in_http.set()
                await finish_http.wait()
                return httpx.Response(200, text="slow-ok")

        db_a = Database(db_path)
        db_b = Database(db_path)
        settings = Settings(db_path=db_path, clock=lambda: now, lease_duration_seconds=30.0)
        worker_a = Dispatcher(db_a, AsyncTTLCache(clock=lambda: now), settings, worker_id="a", transport=SlowTransport())
        worker_b = Dispatcher(
            db_b,
            AsyncTTLCache(clock=lambda: now),
            settings,
            worker_id="b",
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="fast-ok")),
        )

        async def _run():
            task_a = asyncio.create_task(worker_a.run_once(batch_size=1))
            await in_http.wait()
            # Worker A must hold an active expiring lease while awaiting HTTP
            mid_row = db_b.connect().execute(
                "SELECT status, lease_token, lease_expires_at FROM deliveries WHERE id = ?",
                (d1,),
            ).fetchone()
            assert mid_row["status"] == "delivering"
            assert mid_row["lease_token"] is not None
            assert mid_row["lease_expires_at"] is not None and mid_row["lease_expires_at"] > now
            # Worker B MUST claim and complete d2 without blocking on SQLite write lock
            done_b = await worker_b.run_once(batch_size=1)
            assert done_b == 1
            finish_http.set()
            done_a = await task_a
            assert done_a == 1

        asyncio.run(_run())
        rows = db_a.connect().execute("SELECT id, status FROM deliveries ORDER BY id").fetchall()
        assert [(r["id"], r["status"]) for r in rows] == [(d1, "delivered"), (d2, "delivered")]
        db_a.close()
        db_b.close()
