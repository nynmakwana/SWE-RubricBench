# Ticket: Fix Stale Auth/RBAC Cache & Cross-Tenant Resource Leakage

## Background
A security audit surfaced four issues in LedgerFlow's authorization and caching layer:

1. **Stale key revocations & role changes:** After an admin revokes an API key (`DELETE /v1/keys/{id}`) or downgrades a key's role (`PATCH /v1/keys/{id}`), the key continues authenticating with its previous privileges until the cache TTL expires.
2. **Cross-tenant IDOR:** Authenticated users from Tenant A can read or mutate resources belonging to Tenant B when they supply Tenant B's endpoint ID or delivery ID. Cross-tenant lookups must behave identically to missing resources (`404 Not Found`) so ID existence is not leaked.
3. **Stale signing secret in dispatcher:** After rotating an endpoint's signing secret (`POST /v1/endpoints/{id}/rotate-secret`), webhook deliveries continue signing payloads with the old cached secret.
4. **Cache poisoning & stampede:** Mutating a dict returned from the TTL cache corrupts subsequent cache reads for other callers, and concurrent cache misses for the same key trigger redundant DB loads.

## Requirements
- Keep caching **enabled and effective** (repeated auth lookups for an unchanged key must still hit the cache rather than querying the database on every request).
- Immediately invalidate cached auth state on API key revocation and role updates.
- Immediately invalidate cached endpoint config on endpoint secret rotation and deletion.
- Enforce strict `tenant_id` scoping on all single-resource endpoint and delivery routes (`GET`, `DELETE`, `retry`), returning `404` for cross-tenant IDs.
- Protect cached values from caller-side in-place mutation and coalesce concurrent `get_or_load` misses for the same key so the loader executes only once.

## Constraints
- Do not disable caching (`ttl = 0`) to pass invalidation tests.
- Keep diffs minimal and scoped; do not add third-party packages.
