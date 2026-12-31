from __future__ import annotations

from typing import Callable


def is_retryable_status(status_code: int | None) -> bool:
    if status_code is None:
        return True
    return not (200 <= status_code < 300)


def parse_retry_after(header_value: str | None, now: float, max_backoff: float) -> float | None:
    if not header_value:
        return None
    return None


def compute_backoff_seconds(
    attempt: int,
    base_backoff: float,
    max_backoff: float,
    jitter: Callable[[float], float] | None = None,
    retry_after_header: str | None = None,
    now: float = 0.0,
) -> float:
    return base_backoff * (2 ** max(attempt - 1, 0))


def sanitize_error_message(raw: str, secrets_to_redact: list[str] | None = None) -> str:
    return raw
