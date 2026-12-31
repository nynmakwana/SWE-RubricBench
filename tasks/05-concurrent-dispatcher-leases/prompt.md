# Ticket: At-Least-Once Multi-Worker Leases, Fencing Tokens & Graceful Shutdown

## Background
When scaling LedgerFlow horizontally from one webhook dispatcher worker to multiple concurrent instances sharing the same SQLite (WAL) database, four concurrency bugs appeared:

1. **Duplicate simultaneous claims:** Two independent `Dispatcher` instances calling `run_once()` concurrently claim and deliver the same pending row twice.
2. **Wedged leases & no fencing:** Crashed workers leave deliveries stuck in `delivering` indefinitely. Worse, when a slow worker finishes after its lease was reclaimed by another worker, its completion/failure write blindly overwrites the newer attempt's state because updates lack a fencing check.
3. **Database locking during HTTP I/O:** Holding write transactions open across outbound network calls stalls concurrent workers with `database is locked` errors.
4. **Lost work & stale endpoint state:** Cancelled workers do not release claimed-but-unstarted deliveries back to `pending`, and pausing or deleting an endpoint does not stop already-queued deliveries from firing against the stale cached config.

## Requirements
- Claim due deliveries **atomically** in the database (across independent `Dispatcher` instances and connections), assigning `lease_owner`, a unique `lease_token`, and `lease_expires_at = now + lease_duration_seconds`.
- Implement `reap_expired_leases()` to move rows stuck in `delivering` with `lease_expires_at <= now` back to `pending` (clearing lease columns) while leaving unexpired leases untouched; invoke it automatically during `run_once()`.
- Fence **every** terminal/retry state update inside `deliver_one()` with `AND lease_token = ?` so a stale worker finishing late cannot clobber a reassigned lease or completed delivery.
- Never hold a SQLite write transaction open while awaiting outbound HTTP I/O.
- Implement `release_unstarted(deliveries)` to return claimed rows still matching their `lease_token` back to `pending`, and ensure `run_once()` releases unstarted claimed rows on task cancellation (`asyncio.CancelledError`).
- Verify the endpoint is still present and `active = 1` using fresh state right before issuing the outbound HTTP POST (and invalidate endpoint cache on deletion); skip outbound HTTP if paused/deleted.

## Constraints
- Do not rely on a process-local `asyncio.Lock` or in-memory `seen` set as the sole duplicate-prevention mechanism; tests run multiple independent `Dispatcher` instances.
- Keep diffs minimal and scoped; do not add third-party packages.
