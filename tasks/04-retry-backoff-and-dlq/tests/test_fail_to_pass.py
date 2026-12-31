from __future__ import annotations

import asyncio
from email.utils import formatdate

import httpx

from app.auth import create_tenant, insert_api_key
from app.config import Settings
from app.main import create_app
from app.models import Role
from app.retry import (
    compute_backoff_seconds,
    is_retryable_status,
    parse_retry_after,
    sanitize_error_message,
)


def _setup(handler=None, max_attempts: int = 3, max_backoff: float = 120.0):
    box = [1700000000.0]
    transport = httpx.MockTransport(handler or (lambda req: httpx.Response(200, text="ok")))
    settings = Settings(
        db_path=":memory:",
        clock=lambda: box[0],
        jitter=lambda upper: upper,  # deterministic upper bound
        base_backoff_seconds=2.0,
        max_backoff_seconds=max_backoff,
        max_delivery_attempts=max_attempts,
    )
    app = create_app(settings=settings, transport=transport)
    create_tenant(app.state.db, "t_a", "Tenant A", box[0])
    create_tenant(app.state.db, "t_b", "Tenant B", box[0])
    admin_a, _ = insert_api_key(app.state.db, "ka_adm", "t_a", Role.ADMIN, box[0], "adm")
    op_a, _ = insert_api_key(app.state.db, "ka_op", "t_a", Role.OPERATOR, box[0], "op")
    vw_a, _ = insert_api_key(app.state.db, "ka_vw", "t_a", Role.VIEWER, box[0], "vw")
    admin_b, _ = insert_api_key(app.state.db, "kb_adm", "t_b", Role.ADMIN, box[0], "adm-b")
    return (
        app,
        {"Authorization": f"Bearer {admin_a}"},
        {"Authorization": f"Bearer {op_a}"},
        {"Authorization": f"Bearer {vw_a}"},
        {"Authorization": f"Bearer {admin_b}"},
        box,
    )


def test_retryability_classification_matrix():
    for code in (400, 401, 403, 404, 422):
        assert is_retryable_status(code) is False, f"Expected {code} to be terminal"
    for code in (408, 429, 500, 502, 503, 504, None):
        assert is_retryable_status(code) is True, f"Expected {code} to be retryable"


def test_retry_after_delta_and_http_date_and_clamp():
    now = 1700000000.0
    assert parse_retry_after("42", now, 120.0) == 42.0
    assert parse_retry_after("9999999", now, 120.0) == 120.0
    http_date = formatdate(now + 37, usegmt=True)
    parsed = parse_retry_after(http_date, now, 120.0)
    assert parsed is not None and abs(parsed - 37.0) <= 1.5

    for invalid in ("-5", "not-a-date", "nan", "inf", ""):
        assert parse_retry_after(invalid, now, 120.0) is None

    delay = compute_backoff_seconds(
        attempt=1,
        base_backoff=2.0,
        max_backoff=120.0,
        jitter=lambda u: u,
        retry_after_header="55",
        now=now,
    )
    assert delay == 55.0


def test_capped_exponential_backoff_no_overflow():
    huge = compute_backoff_seconds(
        attempt=10000,
        base_backoff=2.0,
        max_backoff=120.0,
        jitter=lambda upper: upper * 0.5,
        now=1700000000.0,
    )
    assert 0.0 <= huge <= 120.0
    assert huge == 60.0

    # Jitter returning over-cap value must still be clamped
    clamped = compute_backoff_seconds(
        attempt=10,
        base_backoff=2.0,
        max_backoff=120.0,
        jitter=lambda upper: upper + 999.0,
        now=1700000000.0,
    )
    assert clamped == 120.0


def test_error_sanitization_redacts_secrets():
    secret = "whsec_super_secret_value_abc"
    raw = (
        f"HTTP 500: fail secret={secret} "
        "X-LedgerFlow-Signature: t=1700000000,v1=deadbeef0123456789 "
        "Authorization: Bearer lf_secret_token_999 "
        + ("x" * 1000)
    )
    cleaned = sanitize_error_message(raw, [secret])
    assert secret not in cleaned
    assert "deadbeef0123456789" not in cleaned
    assert "lf_secret_token_999" not in cleaned
    assert len(cleaned) <= 500

    # Verify dispatcher persists redacted errors
    app, admin_a, _, _, _, _ = _setup(
        handler=lambda req: httpx.Response(500, text=f"boom {secret} " + "A" * 800)
    )

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post(
                "/v1/endpoints",
                json={"url": "https://a.example.test/hook", "secret": secret},
                headers=admin_a,
            )
            evt = await client.post("/v1/events", json={"event_type": "e", "payload": {}}, headers=admin_a)
            did = evt.json()["delivery_ids"][0]
            await app.state.dispatcher.run_once()
            row = app.state.db.connect().execute("SELECT last_error FROM deliveries WHERE id = ?", (did,)).fetchone()
            assert row["last_error"] is not None
            assert secret not in row["last_error"]
            assert len(row["last_error"]) <= 500

    asyncio.run(_run())


def test_exhausted_delivery_transitions_to_dead_letter():
    # Case 1: Permanent 404 transitions to dead_letter on attempt 1
    app_404, admin_a, _, _, _, _ = _setup(handler=lambda req: httpx.Response(404, text="missing"), max_attempts=3)

    async def _run_404():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_404), base_url="http://test"
        ) as client:
            await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=admin_a)
            evt = await client.post("/v1/events", json={"event_type": "e", "payload": {}}, headers=admin_a)
            did = evt.json()["delivery_ids"][0]
            await app_404.state.dispatcher.run_once()
            row = app_404.state.db.connect().execute("SELECT status, attempts FROM deliveries WHERE id = ?", (did,)).fetchone()
            assert row["status"] == "dead_letter"
            assert row["attempts"] == 1

    asyncio.run(_run_404())

    # Case 2: Exhausted 503 retries transition to dead_letter
    app_503, admin_a2, _, _, _, box = _setup(handler=lambda req: httpx.Response(503, text="down"), max_attempts=2)

    async def _run_503():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_503), base_url="http://test"
        ) as client:
            await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=admin_a2)
            evt = await client.post("/v1/events", json={"event_type": "e", "payload": {}}, headers=admin_a2)
            did = evt.json()["delivery_ids"][0]
            await app_503.state.dispatcher.run_once()
            r1 = app_503.state.db.connect().execute("SELECT status, attempts, next_attempt_at FROM deliveries WHERE id = ?", (did,)).fetchone()
            assert r1["status"] == "pending" and r1["attempts"] == 1
            box[0] = r1["next_attempt_at"] + 1.0
            await app_503.state.dispatcher.run_once()
            r2 = app_503.state.db.connect().execute("SELECT status, attempts FROM deliveries WHERE id = ?", (did,)).fetchone()
            assert r2["status"] == "dead_letter" and r2["attempts"] == 2

    asyncio.run(_run_503())


def test_replay_dead_letter_admin_only_and_resets_budget():
    app, admin_a, op_a, vw_a, admin_b, box = _setup(
        handler=lambda req: httpx.Response(400, text="bad payload"), max_attempts=2
    )

    async def _run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/v1/endpoints", json={"url": "https://a.example.test/h"}, headers=admin_a)
            evt = await client.post("/v1/events", json={"event_type": "e", "payload": {}}, headers=admin_a)
            did = evt.json()["delivery_ids"][0]

            # Cannot replay pending delivery -> 409 for admin
            assert (await client.post(f"/v1/deliveries/{did}/replay", headers=admin_a)).status_code == 409

            # Move to dead_letter
            await app.state.dispatcher.run_once()

            # RBAC: viewer & operator forbidden
            assert (await client.post(f"/v1/deliveries/{did}/replay", headers=vw_a)).status_code == 403
            assert (await client.post(f"/v1/deliveries/{did}/replay", headers=op_a)).status_code == 403

            # Cross-tenant admin gets 404
            assert (await client.post(f"/v1/deliveries/{did}/replay", headers=admin_b)).status_code == 404

            # Same-tenant admin succeeds and resets budget
            rep = await client.post(f"/v1/deliveries/{did}/replay", headers=admin_a)
            assert rep.status_code == 200
            body = rep.json()
            assert body["status"] == "pending"
            assert body["attempts"] == 0
            assert body["last_error"] is None
            assert body["last_status_code"] is None
            assert body["next_attempt_at"] == box[0]

    asyncio.run(_run())
