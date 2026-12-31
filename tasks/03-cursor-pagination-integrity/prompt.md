# Ticket: Harden Delivery Listing Pagination, Filter Binding & Input Safety

## Background
Enterprise customers paging through `GET /v1/deliveries` reported several correctness and security defects:

1. **Skipped & duplicated rows:** When multiple deliveries share the same `created_at` timestamp (common during batch ingestion), paging misses or repeats records.
2. **Insecure/fragile cursors:** Cursors are unsigned and unbound to the requesting tenant or active filters — a cursor minted for one filter or tenant can be replayed against another, and malformed cursors trigger HTTP `500` instead of `400`.
3. **Unparameterized filter & unbounded limits:** The `status` filter parameter is interpolated directly into SQL, and callers can request `limit=0`, negative values, or arbitrarily large page sizes.
4. **Inaccurate `has_more` & unnecessary `COUNT(*)`:** Pagination performs an extra full-table `COUNT(*)` scan that ignores active filters and misreports `has_more` under concurrent inserts or exact page boundaries.

## Requirements
- Implement stable keyset pagination ordered by `(created_at DESC, id DESC)` with a composite tie-breaker cursor so rows with identical timestamps are never skipped or duplicated.
- Sign/authenticate opaque cursors using the configured `cursor_secret` and bind them to the requesting `tenant_id` plus normalized filter state (`status`, `event_id`, `endpoint_id`).
  - Malformed, tampered, cross-filter, or cross-tenant cursors must return HTTP `400 Bad Request` (never `500` and never silently reset to page 1).
- Parameterize all SQL filter predicates so crafted filter values cannot inject SQL or bypass tenant isolation.
- Enforce `1 <= limit <= 100` (returning `422` or `400` on out-of-range values).
- Compute `has_more` accurately using a `limit + 1` fetch with **no** `SELECT COUNT(*)` query.

## Constraints
- Do not switch to `OFFSET`-based pagination.
- Preserve existing response shape (`items`, `next_cursor`, `has_more`).
- Keep diffs minimal and scoped; do not add third-party packages.
