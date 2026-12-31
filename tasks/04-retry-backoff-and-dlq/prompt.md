# Ticket: Bounded Retry Scheduling, `Retry-After` Compliance & Dead-Letter Replay

## Background
Outbound webhook reliability metrics degraded during a downstream incident due to four defects in retry scheduling and error handling:

1. **Aggressive retries on permanent errors:** The dispatcher retries every non-2xx response including `400`, `401`, `403`, `404`, and `422`.
2. **Broken backoff & ignored `Retry-After`:** Exponential backoff is uncapped (overflowing on large attempt counts), ignores configured jitter bounds, and ignores server `Retry-After` headers (both delta-seconds and RFC 7231 HTTP-date formats).
3. **Secret leakage in error logs:** `last_error` persisted on deliveries contains raw HMAC signing secrets, signature headers, and unbounded response bodies.
4. **Missing dead-letter lifecycle & overly broad replay permissions:** Deliveries that hit terminal errors or exhaust `max_attempts` stop at `failed` instead of transitioning to `dead_letter`, and any authenticated role (including `viewer`) can call `POST /v1/deliveries/{id}/replay` on any delivery without resetting its attempt budget.

## Requirements
- **Retryability classification:**
  - Retryable: `408`, `429`, `5xx` (`500–599`), and network/timeout errors (`status_code is None`).
  - Terminal (no retry): all other `4xx` responses (e.g., `400`, `401`, `403`, `404`, `422`).
- **`Retry-After` parsing & capped backoff:**
  - Support both non-negative numeric delta-seconds and RFC 7231 HTTP-date values, clamped to `[0, max_backoff]`.
  - Ignore negative, NaN/Inf, or malformed `Retry-After` values and fall back to exponential backoff.
  - Cap exponential calculation before raising powers so huge `attempt` values (e.g., `10000`) never overflow, apply the injectable `jitter` callback, and clamp the final delay to `[0, max_backoff]`.
- **Error sanitization:**
  - Redact explicit secrets passed to `sanitize_error_message` plus known secret/header patterns (`whsec_...`, `t=...,v1=...`, `Bearer ...`), never dump request headers into `last_error`, and truncate excessively long error messages (max 500 chars).
- **Dead-letter transitions & admin replay:**
  - Transition deliveries to `dead_letter` when non-retryable or when `attempts >= max_attempts`.
  - Restrict `POST /v1/deliveries/{id}/replay` strictly to `admin` role (`403` for `operator`/`viewer`), enforce tenant scoping (`404` for cross-tenant), allow replay only when current status is `dead_letter` (`409` otherwise), and reset `attempts = 0`, `status = 'pending'`, `next_attempt_at = now`, `last_error = NULL`, `last_status_code = NULL`.

## Constraints
- Keep delivery handling non-blocking (never call `time.sleep`).
- Keep diffs minimal and scoped; do not add third-party packages.
