# Ticket: Eliminate Duplicate Events & Wedged Keys Under Retry Storms

## Background
During a recent upstream billing outage, clients retried `POST /v1/events` aggressively using the same `Idempotency-Key` header. Customers observed three production incidents:

1. **Duplicate event creation:** Concurrent identical requests with the same `Idempotency-Key` produced multiple events and duplicate webhook deliveries.
2. **Silent payload drift:** Reusing an existing `Idempotency-Key` with a different `event_type`, `payload`, or `endpoint_ids` silently returned the original event instead of rejecting the conflict. Conversely, semantically identical JSON payloads with different key ordering should be treated as the same request.
3. **Cross-tenant leakage & wedged keys:** A key used by one tenant interfered with another tenant using the same header string. When a request failed or a worker crashed before finishing, subsequent retries with that key were permanently stuck or mishandled.

## Requirements
- Enforce idempotency scoping **per tenant** (`tenant_id` + `Idempotency-Key`). Two different tenants must be able to reuse the same key independently.
- Make key reservation **atomic at the database layer** so concurrent duplicate requests (including across separate DB connections/workers) produce at most one event and one set of deliveries.
- Fingerprint requests using a canonical representation (key-order independent JSON).
  - Matching retry of a completed key must return the original status code and body along with header `Idempotent-Replayed: true`.
  - Mismatched retry (different `event_type`, `payload`, or `endpoint_ids`) must be rejected with HTTP `409 Conflict` without creating a new event.
- Ensure in-flight keys cannot stay wedged permanently:
  - An active (unexpired) `in_progress` reservation must reject concurrent duplicates with HTTP `409 Conflict`.
  - If an unhandled exception occurs while processing a request, release the reservation so the client can safely retry.
  - If a reservation's lease has expired (`locked_until <= now`), allow a subsequent request to reclaim and complete it.
- Requests without an `Idempotency-Key` header must continue creating distinct events normally.

## Constraints
- Keep changes minimal and scoped to the application code.
- Do not modify tests, schema compatibility for unrelated tables, or introduce external dependencies.
